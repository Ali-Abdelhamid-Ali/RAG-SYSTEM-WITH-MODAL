"""Offline export invariants and refusal tests; no Bench, daemon or network."""
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile

import pytest

from tools.release.archive_app import archive_app
from tools.release.export_app_repo import ROOT, SDK, SDK_SHA256, export_app, verify_export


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
    before = (app / 'SOURCE-REVISION.json').read_bytes()
    with pytest.raises(ValueError, match='never overwritten'):
        export_app(ROOT, app)
    assert (app / 'SOURCE-REVISION.json').read_bytes() == before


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
    assert config['tool']['setuptools']['packages']['find']['include'] == ['raven_chat_bridge', 'raven_chat_bridge.*', 'contracts.assistant_v2', 'contracts.assistant_v2.*', 'contracts.assistant_v21', 'contracts.assistant_v21.*']
    assert 'scr' not in (app / 'pyproject.toml').read_text().split('[tool.bench]')[0].replace('description', '')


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
        assert 'raven_chat_bridge/full_file_transport.py' in names
        assert 'raven_chat_bridge/full_academic_outbox.py' in names
        for module in ('full_turns','full_files','full_checkpoints','full_native_control','full_academic_sync'):
            assert 'raven_chat_bridge/'+module+'.py' in names
        for doctype in ('assistant_full_turn','assistant_full_decision','assistant_full_private_resource','assistant_full_academic_dirty'):
            assert 'raven_chat_bridge/raven_chat_bridge/doctype/'+doctype+'/'+doctype+'.json' in names
        assert 'raven_chat_bridge/raven_chat_bridge/doctype/assistant_full_academic_event/assistant_full_academic_event.json' in names
        assert 'raven_chat_bridge/raven_chat_bridge/doctype/assistant_full_academic_transfer/assistant_full_academic_transfer.json' in names
        assert 'raven_chat_bridge/full_sources.py' in names
        assert 'raven_chat_bridge/full_academic.py' in names
        assert 'raven_chat_bridge/raven_chat_bridge/doctype/assistant_full_source/assistant_full_source.json' in names
        assert 'raven_chat_bridge/raven_chat_bridge/doctype/assistant_full_source/assistant_full_source.py' in names
        assert 'raven_chat_bridge/v21_models.py' in names
        assert 'contracts/assistant_v21/models.py' in names
        assert 'contracts/assistant_v21/rules.py' in names
        assert wheel.read('raven_chat_bridge/v21_models.py')==wheel.read('contracts/assistant_v21/models.py')
        assert wheel.read('raven_chat_bridge/realtime/handlers.js')==(ROOT/'bridge/raven_chat_bridge/realtime/handlers.js').read_bytes()
        assert not any(n.startswith(('scr/', 'infrastructure/', 'tests/', 'vendor/', 'deploy/')) for n in names)
    with tarfile.open(next(output.glob('*.tar.gz'))) as tar:
        names = {m.name.split('/', 1)[1] for m in tar if '/' in m.name}
        assert {'vendor/' + SDK, 'SOURCE-REVISION.json', 'SBOM.cdx.json', 'contracts/endpoint_contracts.json'} <= names
        assert not any(n.startswith(('scr/', 'infrastructure/')) for n in names)
        for relative in ('realtime/handlers.js','raven_chat_bridge/realtime/handlers.js'):
            member=next(m for m in tar if m.name.endswith('/'+relative) and m.name.split('/',1)[1]==relative)
            assert tar.extractfile(member).read()==(ROOT/'bridge'/relative).read_bytes()


def test_exported_full_contracts_are_pure_and_mirrors_remain_exact(app, tmp_path):
    canonical=app/'contracts/assistant_v21'
    package=app/'raven_chat_bridge'
    assert (canonical/'models.py').read_bytes()==(package/'v21_models.py').read_bytes()
    assert (canonical/'rules.py').read_bytes().replace(b'from contracts.assistant_v21.models import (',b'from raven_chat_bridge.v21_models import (')==(package/'v21_rules.py').read_bytes()
    assert not (app/'scr').exists()
    assert not any(path.is_symlink() or path.name.startswith('.env') for path in app.rglob('*'))

    # The same path-portable C1 mirror test must work in the standalone app.
    import os
    result=subprocess.run([sys.executable,'-I','-B','-m','pytest','-q','--noconftest','-c','/dev/null',
        '-p','no:cacheprovider','--junitxml='+str(tmp_path/'standalone-c1.xml'),
        str(app/'tests/test_v21_contract_mirror.py')],cwd=app,capture_output=True,text=True,timeout=30,
        env={'PATH':os.defpath,'PYTEST_DISABLE_PLUGIN_AUTOLOAD':'1','PYTHONDONTWRITEBYTECODE':'1','PYTHON_DOTENV_DISABLED':'1'})
    assert result.returncode==0,result.stdout+result.stderr
    import xml.etree.ElementTree as ET
    cases=list(ET.parse(tmp_path/'standalone-c1.xml').iter('testcase'))
    assert len(cases)==3 and not any(case.find('skipped') is not None for case in cases)
