"""RC2 version and named builder contracts, with offline Docker transport."""
import json
from pathlib import Path

import pytest

from test.tools.production.test_release_scripts import (
    _BUILD,
    _INSTALL,
    _build,
    _calls,
    _reseal,
    _run,
    _server_root,
    _sums_digest,
)
from test.tools.production.test_release_scripts import fake as _fake_fixture
from test.tools.production.test_release_scripts import repo as _repo_fixture

fake = _fake_fixture
repo = _repo_fixture


@pytest.mark.parametrize('option,value', [
    ('--release-version', 'mvp-00.0.1-rc2'),
    ('--release-version', 'mvp-0.0.1-rc0'),
    ('--release-version', 'mvp-0.0.1;echo bad'),
    ('--builder', '../default'),
    ('--builder', 'bad name'),
    ('--platform', 'linux/amd64,linux/arm64'),
])
def test_invalid_options_have_no_docker_side_effect(repo, fake, option, value):
    path, commit = repo
    result = _run(_BUILD, [commit, '--repo', str(path), option, value], fake, Path(fake['build_state']))
    assert result.returncode != 0
    assert not _calls(fake)


def test_versioned_bundle_installs_and_tags_are_immutable(repo, fake, tmp_path):
    path, commit = repo
    args = [commit, '--repo', str(path), '--release-version', 'mvp-0.0.1-rc2']
    result = _run(_BUILD, args, fake, Path(fake['build_state']))
    assert result.returncode == 0, result.stderr
    bundle = path / 'dist' / f'release-{commit}'
    manifest = json.loads((bundle / 'release-manifest.json').read_text())
    assert manifest['release_version'] == 'mvp-0.0.1-rc2'
    for image in manifest['images']:
        if image['role'] in ('app', 'gateway'):
            assert image['ref'] == f"rag-assistant-{image['role']}:mvp-0.0.1-rc2-{commit[:12]}-amd64"
    root = _server_root(tmp_path)
    installed = _run(_INSTALL, [str(bundle), '--root', str(root), '--expect-sums-sha256', _sums_digest(bundle)], fake, Path(fake['server_state']))
    assert installed.returncode == 0, installed.stderr
    second = _run(_BUILD, [*args, '--out', str(tmp_path / 'another-output')], fake, Path(fake['build_state']))
    assert second.returncode != 0
    assert 'never overwritten' in second.stderr


def test_named_builder_uses_buildx_load_serially(repo, fake):
    # Adapter keeps the existing fake transport unchanged while recording the
    # real buildx argv before translating it into its supported legacy verb.
    docker = Path(fake['docker'])
    original = docker.read_text()
    transport = docker.with_name('transport')
    transport.write_text(original)
    transport.chmod(0o755)
    docker.write_text('''#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
if args[:2] == ['buildx', 'build']:
    with open(os.environ['FAKE_DOCKER_LOG'], 'a') as out:
        out.write(json.dumps(args) + '\\n')
    assert args[2:5] == ['--builder', 'rc2-bounded', '--load']
    args = ['build', *args[5:]]
sys.exit(subprocess.call([os.path.join(os.path.dirname(__file__), 'transport'), *args]))
''')
    path, commit = repo
    result = _run(_BUILD, [commit, '--repo', str(path), '--builder', 'rc2-bounded'], fake, Path(fake['build_state']))
    assert result.returncode == 0, result.stderr
    builds = [call for call in _calls(fake) if call[:2] == ['buildx', 'build']]
    assert len(builds) == 2
    for call in builds:
        assert '--provenance=false' in call and '--sbom=false' in call
        assert call[call.index('--platform') + 1] == 'linux/amd64'


@pytest.mark.parametrize('field,value', [
    ('release_version', 'mvp-0.0.1-rc0'),
    ('release_version', 'mvp-0.0.1-rc2'),
    ('platform', 'linux/arm64'),
    ('platform', 'linux/amd64,linux/arm64'),
])
def test_installer_rejects_malformed_or_mixed_manifest(repo, fake, tmp_path, field, value):
    bundle = _build(repo, fake)
    manifest_path = bundle / 'release-manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest[field] = value
    manifest_path.write_text(json.dumps(manifest))
    sums = _reseal(bundle)
    before = len(_calls(fake))
    result = _run(_INSTALL, [str(bundle), '--root', str(_server_root(tmp_path)), '--expect-sums-sha256', sums], fake, Path(fake['server_state']))
    assert result.returncode != 0
    assert not any(call[0] == 'load' for call in _calls(fake)[before:])
