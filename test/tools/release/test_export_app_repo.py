"""Offline export invariants and refusal tests; no Bench, daemon or network."""
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile

import pytest

from tools.release.archive_app import archive_app
from tools.release.export_app_repo import (
    LEGACY_POLICY_ENV,
    LEGACY_PROVENANCE,
    PATCH_SECTIONS,
    PROVENANCE,
    ROOT,
    SDK,
    SDK_SHA256,
    export_app,
    parse_frappe_patches,
    parse_provenance,
    provenance_bytes,
    verify_export,
)


@pytest.fixture
def app(tmp_path):
    path = tmp_path / 'app'
    export_app(ROOT, path, worktree=True)
    return path


def test_two_frozen_exports_and_archives_are_identical(tmp_path, snapshot_repo):
    first, second = tmp_path / 'first', tmp_path / 'second'
    one = export_app(snapshot_repo, first)
    two = export_app(snapshot_repo, second)
    assert one == two
    assert one['source_mode'] == 'git'
    for path in first.rglob('*'):
        other = second / path.relative_to(first)
        assert path.stat().st_mode == other.stat().st_mode
        assert path.stat().st_mtime == other.stat().st_mtime
        if path.is_file():
            assert path.read_bytes() == other.read_bytes()
    a, b = tmp_path / 'a.tar', tmp_path / 'b.tar'
    archive_app(first, a)
    archive_app(second, b)
    assert a.read_bytes() == b.read_bytes()
    with tarfile.open(a) as tar:
        assert all(m.isfile() or m.isdir() for m in tar)


@pytest.mark.parametrize('name', ['scr/main.py', 'infrastructure/compose.yml', '.env', '.env.production', 'deploy/.env.sample', 'secrets/key.json'])
def test_verifier_refuses_forbidden_paths_before_provenance(app, name):
    target = app / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('data')
    with pytest.raises(ValueError, match='forbidden export path'):
        verify_export(app)


@pytest.mark.parametrize('directory', [False, True])
def test_verifier_refuses_file_and_directory_symlinks(app, tmp_path, directory):
    target = tmp_path / 'target'
    if directory:
        target.mkdir()
    else:
        target.write_text('data')
    (app / 'link').symlink_to(target, target_is_directory=directory)
    with pytest.raises(ValueError, match='symlink'):
        verify_export(app)


def test_verifier_refuses_symlink_root(app, tmp_path):
    alias = tmp_path / 'alias'
    alias.symlink_to(app)
    with pytest.raises(ValueError, match='root symlink'):
        verify_export(alias)


@pytest.mark.parametrize('credential', [b'-----BEGIN PRIVATE KEY-----', b'api_key = "' + b'x' * 32 + b'"'])
def test_verifier_refuses_secret_patterns_without_echoing_values(app, credential):
    (app / 'leak.txt').write_bytes(credential)
    with pytest.raises(ValueError, match='potential secret refused') as caught:
        verify_export(app)
    assert credential.decode() not in str(caught.value)


def test_wheel_pin_tampering_and_old_sdk_are_refused_or_absent(app):
    from tools.release.export_app_repo import scan
    wheel = app / 'vendor' / SDK
    assert SDK_SHA256 in (app / 'pyproject.toml').read_text()
    assert not (app / 'vendor/raven_service_auth-0.1.1-py3-none-any.whl').exists()
    # A credential concealed in an otherwise valid zip is detected before hashes.
    with zipfile.ZipFile(wheel, mode='a') as archive:
        archive.writestr('hidden/.env', 'data')
    with pytest.raises(ValueError, match='forbidden export path'):
        scan(wheel.name, wheel.read_bytes())


def test_existing_output_is_not_overwritten(app):
    before = (app / PROVENANCE).read_bytes()
    with pytest.raises(ValueError, match='never overwritten'):
        export_app(ROOT, app)
    assert (app / PROVENANCE).read_bytes() == before


def test_source_links_are_not_dereferenced(tmp_path):
    repo = tmp_path / 'repo'
    shutil.copytree(ROOT / 'bridge', repo / 'bridge', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    (repo / 'bridge/raven_chat_bridge/hidden').symlink_to(ROOT / 'scr')
    # A synthetic Git repository is needed only to identify the base commit.
    for command in (['init', '-q'], ['add', '.'], ['-c', 'user.name=test', '-c', 'user.email=test@invalid', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture']):
        subprocess.run(['git', '-C', str(repo), *command], check=True)
    for worktree in (False, True):
        with pytest.raises(ValueError, match='source (?:symlink|link)'):
            export_app(repo, tmp_path / ('worktree' if worktree else 'frozen'), worktree=worktree)


def test_export_metadata_supports_bench_and_only_bridge_packages(app):
    config = tomllib.loads((app / 'pyproject.toml').read_text())
    assert config['project']['name'] == config['tool']['bench']['app_name'] == 'raven_chat_bridge'
    assert config['project']['requires-python'] == '>=3.12'
    assert config['tool']['setuptools']['packages']['find']['include'] == ['raven_chat_bridge', 'raven_chat_bridge.*', 'contracts.assistant_v2', 'contracts.assistant_v2.*']
    assert 'scr' not in (app / 'pyproject.toml').read_text().split('[tool.bench]')[0].replace('description', '')


def test_export_preserves_frappe_14_plus_patch_sections(app):
    patches = (app / 'raven_chat_bridge/patches.txt').read_bytes()
    parsed = parse_frappe_patches(patches)

    assert tuple(parsed) == PATCH_SECTIONS
    assert parsed['pre_model_sync'] == []
    assert parsed['post_model_sync'][-1] == 'raven_chat_bridge.ui_actions'


def test_app_wheel_and_sdist_build_offline_without_backend(app, tmp_path):
    # Build through the PEP 517 backend using already installed setuptools/wheel.
    output = tmp_path / 'dist'
    output.mkdir()
    for method in ('build_wheel', 'build_sdist'):
        result = subprocess.run([sys.executable, '-c',
                                 f'import setuptools.build_meta as b; import sys; b.{method}(sys.argv[1])', str(output)],
                                cwd=app, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
    with zipfile.ZipFile(next(output.glob('*.whl'))) as wheel:
        names = set(wheel.namelist())
        assert 'raven_chat_bridge/hooks.py' in names
        assert 'raven_chat_bridge/patches.txt' in names
        assert not any(n.startswith(('scr/', 'infrastructure/', 'tests/', 'vendor/', 'deploy/')) for n in names)
    with tarfile.open(next(output.glob('*.tar.gz'))) as tar:
        names = {m.name.split('/', 1)[1] for m in tar if '/' in m.name}
        assert {'vendor/' + SDK, PROVENANCE, 'SBOM.cdx.json', 'contracts/endpoint_contracts.json'} <= names
        assert not any(n.startswith(('scr/', 'infrastructure/')) for n in names)


def test_legacy_json_metadata_is_absent_and_ambiguous_forms_refused(app):
    assert not (app / LEGACY_PROVENANCE).exists()
    (app / LEGACY_PROVENANCE).write_text('{}')
    with pytest.raises(ValueError, match='exactly one provenance'):
        verify_export(app)


def test_module_provenance_tampering_is_refused(app):
    path = app / PROVENANCE
    revision = parse_provenance(path.read_bytes(), PROVENANCE)
    revision['tree_sha256'] = '0' * 64
    path.write_bytes(provenance_bytes(revision))
    with pytest.raises(ValueError, match='digests/tree hash mismatch'):
        verify_export(app)


def test_python_only_reexport_changes_no_agent_migration_paths(tmp_path, snapshot_repo):
    from tools.press_rollout.code_only_check import check, path_reason

    first, second = tmp_path / 'first', tmp_path / 'second'
    export_app(snapshot_repo, first)
    path = snapshot_repo / 'bridge/raven_chat_bridge/code_only_probe.py'
    path.write_text('VALUE = 1\n')
    subprocess.run(['git', '-C', str(snapshot_repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(snapshot_repo), '-c', 'user.name=Fixture',
                    '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                    'commit', '-qm', 'code-only probe'], check=True)
    export_app(snapshot_repo, second)
    changed = {p.relative_to(second).as_posix() for p in second.rglob('*')
               if p.is_file() and (not (first / p.relative_to(second)).exists()
                   or p.read_bytes() != (first / p.relative_to(second)).read_bytes())}
    assert changed == {'raven_chat_bridge/code_only_probe.py', PROVENANCE}
    assert all(path_reason(name) is None for name in changed)

    # Compare actual exported commits, including generated metadata, end to end.
    exported_repo = tmp_path / 'exported-git'
    exported_repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(exported_repo)], check=True)
    commits = []
    for source in (first, second):
        shutil.copytree(source, exported_repo, dirs_exist_ok=True)
        subprocess.run(['git', '-C', str(exported_repo), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(exported_repo), '-c', 'user.name=Fixture',
                        '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                        'commit', '-qm', 'export snapshot'], check=True)
        commits.append(subprocess.check_output(['git', '-C', str(exported_repo),
                                               'rev-parse', 'HEAD'], text=True).strip())
    assert check(exported_repo, *commits) == []


def test_export_omits_development_tests_without_changing_runtime_files(tmp_path, snapshot_repo):
    first, second = tmp_path / 'first', tmp_path / 'second'
    export_app(snapshot_repo, first)
    fixture = snapshot_repo / 'bridge/tests/fixtures/export-only-test.json'
    fixture.write_text('{"synthetic": true}\n')
    subprocess.run(['git', '-C', str(snapshot_repo), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(snapshot_repo), '-c', 'user.name=Fixture',
                    '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                    'commit', '-qm', 'add test fixture'], check=True)
    export_app(snapshot_repo, second)

    first_runtime = {path.relative_to(first).as_posix(): path.read_bytes()
                     for path in first.rglob('*') if path.is_file() and path.name != PROVENANCE.rsplit('/', 1)[-1]}
    second_runtime = {path.relative_to(second).as_posix(): path.read_bytes()
                      for path in second.rglob('*') if path.is_file() and path.name != PROVENANCE.rsplit('/', 1)[-1]}
    assert first_runtime == second_runtime
    assert not any(name.startswith('tests/') for name in second_runtime)


def test_archive_refuses_development_only_paths(app, tmp_path):
    test_file = app / 'tests/fixtures/must-not-ship.json'
    test_file.parent.mkdir(parents=True)
    test_file.write_text('{}\n')

    with pytest.raises(ValueError, match='development-only paths'):
        archive_app(app, tmp_path / 'app-repo.tar')


@pytest.mark.parametrize('legacy', [False, True])
def test_transition_readers_preserve_hashes_and_postdeploy_flip(app, tmp_path, monkeypatch, legacy):
    from tools.release.archive_app import verify_archive

    revision = verify_export(app)
    if legacy:
        (app / PROVENANCE).unlink()
        (app / LEGACY_PROVENANCE).write_bytes(provenance_bytes(revision, LEGACY_PROVENANCE))
        (app / LEGACY_PROVENANCE).chmod(0o644)
    monkeypatch.setenv(LEGACY_POLICY_ENV, '1')
    assert verify_export(app) == revision
    archive = tmp_path / 'transition.tar'
    archive_app(app, archive)
    assert verify_archive(archive, revision)
    monkeypatch.setenv(LEGACY_POLICY_ENV, '0')
    if legacy:
        for verify in (lambda: verify_export(app), lambda: verify_archive(archive, revision)):
            with pytest.raises(ValueError, match='legacy JSON provenance refused'):
                verify()
    else:
        assert verify_export(app) == revision
        assert verify_archive(archive, revision)
    # The transition never weakens content integrity for either filename.
    monkeypatch.setenv(LEGACY_POLICY_ENV, '1')
    (app / 'raven_chat_bridge/hooks.py').write_text('# tampered\n')
    with pytest.raises(ValueError, match='digests/tree hash mismatch'):
        verify_export(app)


def test_invalid_transition_policy_fails_closed(app, monkeypatch):
    monkeypatch.setenv(LEGACY_POLICY_ENV, 'yes')
    with pytest.raises(ValueError, match='invalid legacy provenance policy'):
        verify_export(app)


@pytest.mark.parametrize('legacy', [False, True])
def test_package_reader_supports_both_transition_formats(app, tmp_path, monkeypatch, legacy):
    import json

    from tools.release.check_package import check_package
    from tools.release.export_app_repo import canonical, digest, inventory

    if legacy:
        revision = verify_export(app)
        manifest = app / 'MANIFEST.in'
        manifest.write_text(manifest.read_text().replace(PROVENANCE, LEGACY_PROVENANCE))
        (app / PROVENANCE).unlink()
        entries = inventory(app)
        revision.update(files=entries, tree_sha256=digest(canonical(entries)))
        (app / LEGACY_PROVENANCE).write_bytes(canonical(revision))
        (app / LEGACY_PROVENANCE).chmod(0o644)
        assert json.loads((app / LEGACY_PROVENANCE).read_bytes()) == revision
    monkeypatch.setenv(LEGACY_POLICY_ENV, '1' if legacy else '0')
    check_package(app, tmp_path / 'built')


def test_source_only_revision_changes_only_generated_module(tmp_path, snapshot_repo):
    first, second = tmp_path / 'one', tmp_path / 'two'
    export_app(snapshot_repo, first)
    subprocess.run(['git', '-C', str(snapshot_repo), '-c', 'user.name=Fixture',
                    '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                    'commit', '--allow-empty', '-qm', 'source revision only'], check=True)
    export_app(snapshot_repo, second)
    one = {p.relative_to(first).as_posix(): p.read_bytes() for p in first.rglob('*') if p.is_file()}
    two = {p.relative_to(second).as_posix(): p.read_bytes() for p in second.rglob('*') if p.is_file()}
    assert one.keys() == two.keys()
    assert {name for name in one if one[name] != two[name]} == {PROVENANCE}
    assert one['MANIFEST.in'] == (snapshot_repo / 'bridge/MANIFEST.in').read_bytes()


@pytest.mark.parametrize('name', [PROVENANCE, 'SOURCE-REVISION', LEGACY_PROVENANCE])
def test_readers_resolve_all_transition_formats(app, name):
    from tools.release.export_app_repo import provenance_path

    revision = verify_export(app)
    (app / PROVENANCE).unlink()
    (app / name).write_bytes(provenance_bytes(revision, name))
    assert verify_export(app) == revision
    assert parse_provenance(provenance_path(app).read_bytes(), name) == revision


@pytest.mark.parametrize('raw', [b'REVISION = __import__("os").environ\n',
                                 b'REVISION = {}\nraise RuntimeError("executed")\n',
                                 b'REVISION = OTHER = {}\n'])
def test_candidate_module_is_never_executed(app, raw):
    (app / PROVENANCE).write_bytes(raw)
    with pytest.raises(ValueError, match='invalid source revision module'):
        verify_export(app)


def test_generated_module_is_importable_by_installed_bridge(app):
    import importlib.util

    revision = verify_export(app)
    spec = importlib.util.spec_from_file_location('exported_source_revision', app / PROVENANCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.REVISION == revision
