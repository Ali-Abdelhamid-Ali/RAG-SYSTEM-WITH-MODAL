"""Registry copy stays disabled until explicitly configured; transport is fake."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools.release.build_manifest import build_manifest
from tools.release.export_app_repo import canonical
from tools.release.publish_images import publish

from .test_manifest import release as _release_fixture

release = _release_fixture


def test_registry_copy_disabled_without_opt_in(monkeypatch, tmp_path):
    monkeypatch.delenv('RELEASE_PUSH_IMAGES', raising=False)
    with pytest.raises(ValueError, match='disabled'):
        publish(tmp_path)


def test_registry_copy_preserves_bound_digests_and_keeps_credentials_off_argv(monkeypatch, release):
    app, images, record, _ = release
    directory = images.parent
    manifest = build_manifest(app, images, record['source_commit'], 'head')
    (directory / 'release-manifest.json').write_bytes(canonical(manifest))
    monkeypatch.setenv('RELEASE_PUSH_IMAGES', 'true')
    monkeypatch.setenv('RELEASE_REGISTRY', 'registry.university.invalid/assistant')
    monkeypatch.setenv('RELEASE_REGISTRY_USER', 'synthetic-user')
    monkeypatch.setenv('RELEASE_REGISTRY_PASSWORD', 'synthetic-password')
    calls = []
    authpaths = []

    def copy(command, *, check):
        assert check and command[:4] == ['skopeo', 'copy', '--all', '--preserve-digests']
        assert 'synthetic-password' not in ' '.join(command)
        authpath = Path(command[command.index('--authfile') + 1])
        assert os.stat(authpath).st_mode & 0o777 == 0o600
        assert json.loads(authpath.read_text())['auths']
        authpaths.append(authpath)
        expected = manifest['images'][len(calls)]['digest']
        Path(command[command.index('--digestfile') + 1]).write_text(expected + '\n')
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr('tools.release.publish_images.subprocess.run', copy)
    publish(directory)
    assert len(calls) == 3
    assert all(not path.exists() for path in authpaths)
    receipt = json.loads((directory / 'published-images.json').read_text())
    assert receipt['source_commit'] == manifest['source_commit']
    assert [i['digest'] for i in receipt['images']] == [i['digest'] for i in manifest['images']]


def test_registry_copy_validates_all_archives_before_first_write(monkeypatch, release):
    app, images, record, _ = release
    manifest = build_manifest(app, images, record['source_commit'], 'head')
    (images.parent / 'release-manifest.json').write_bytes(canonical(manifest))
    (images.parent / 'gateway.oci.tar').write_bytes(b'broken')
    monkeypatch.setenv('RELEASE_PUSH_IMAGES', 'true')
    monkeypatch.setenv('RELEASE_REGISTRY', 'registry.university.invalid/assistant')
    calls = []
    monkeypatch.setattr('tools.release.publish_images.subprocess.run', lambda *a, **kw: calls.append(a))
    import tarfile
    with pytest.raises(tarfile.TarError):
        publish(images.parent)
    assert calls == []
