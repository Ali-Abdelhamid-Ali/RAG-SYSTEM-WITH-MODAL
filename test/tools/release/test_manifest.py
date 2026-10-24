import io
import json
import tarfile

import pytest

from tools.release.archive_app import archive_app
from tools.release.build_manifest import build_manifest
from tools.release.export_app_repo import PROVENANCE, canonical, digest, export_app, provenance_bytes


def image_archive(path, commit):
    config = canonical({'os': 'linux', 'architecture': 'amd64', 'config': {'Labels': {'org.opencontainers.image.revision': commit}}})
    layer = b'layer fixture'
    blobs = {}

    def descriptor(raw, media):
        sha = digest(raw)
        blobs['blobs/sha256/' + sha] = raw
        return {'mediaType': media, 'digest': 'sha256:' + sha, 'size': len(raw)}

    config_desc = descriptor(config, 'application/vnd.oci.image.config.v1+json')
    layer_desc = descriptor(layer, 'application/vnd.oci.image.layer.v1.tar')
    document = canonical({'schemaVersion': 2, 'config': config_desc, 'layers': [layer_desc]})
    root = descriptor(document, 'application/vnd.oci.image.manifest.v1+json')
    blobs['index.json'] = canonical({'schemaVersion': 2, 'manifests': [root]})
    with tarfile.open(path, 'w') as tar:
        for name, raw in blobs.items():
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return root['digest']


@pytest.fixture
def release(tmp_path, snapshot_repo):
    app = tmp_path / 'app'
    revision = export_app(snapshot_repo, app)
    archive_app(app, tmp_path / 'app-repo.tar')
    images = []
    for role in ('api', 'gateway', 'retrieval'):
        archive = tmp_path / f'{role}.oci.tar'
        sha = image_archive(archive, revision['monorepo_commit'])
        images.append({'role': role, 'archive': archive.name, 'digest': sha, 'archive_sha256': digest(archive.read_bytes())})
    record = {'source_commit': revision['monorepo_commit'], 'images': images}
    path = tmp_path / 'images.json'
    path.write_bytes(canonical(record))
    return app, path, record, revision


def test_manifest_binds_source_export_images_and_schema(release):
    app, path, record, revision = release
    manifest = build_manifest(app, path, record['source_commit'], '20261019_head')
    assert manifest['source_commit'] == revision['monorepo_commit']
    assert manifest['app_export']['tree_sha256'] == revision['tree_sha256']
    assert manifest['app_export']['archive_sha256'] == digest((path.parent / 'app-repo.tar').read_bytes())
    assert manifest['images'] == record['images']
    assert manifest['alembic_head'] == '20261019_head'
    assert manifest['retrieval'] == 'included'


@pytest.mark.parametrize('tamper', ['source', 'digest', 'archive', 'label', 'extra-role', 'review-export', 'app-archive'])
def test_manifest_refuses_broken_binding(release, tamper):
    app, path, record, revision = release
    if tamper == 'source':
        record['source_commit'] = 'f' * 40
    elif tamper == 'digest':
        record['images'][0]['digest'] = 'sha256:' + '0' * 64
    elif tamper == 'archive':
        (path.parent / 'api.oci.tar').write_bytes(b'corrupt')
    elif tamper == 'label':
        archive = path.parent / 'api.oci.tar'
        record['images'][0]['digest'] = image_archive(archive, 'f' * 40)
        record['images'][0]['archive_sha256'] = digest(archive.read_bytes())
    elif tamper == 'app-archive':
        (path.parent / 'app-repo.tar').write_bytes(b'corrupt')
    elif tamper == 'extra-role':
        record['images'][0]['role'] = 'backend-in-bench'
    else:
        revision['source_mode'] = 'worktree-review'
        (app / PROVENANCE).write_bytes(provenance_bytes(revision))
    path.write_bytes(canonical(record))
    with pytest.raises((ValueError, tarfile.TarError)):
        build_manifest(app, path, revision['monorepo_commit'], 'head')


@pytest.mark.parametrize('head', ['', 'one\ntwo', 'one (head)', '../head'])
def test_manifest_refuses_missing_or_multiple_heads(release, head):
    app, path, record, _ = release
    with pytest.raises(ValueError, match='Alembic head'):
        build_manifest(app, path, record['source_commit'], head)


def test_sbom_is_honest_about_unresolved_ranges(release):
    app, _, _, _ = release
    sbom = json.loads((app / 'SBOM.cdx.json').read_text())
    assert sbom['bomFormat'] == 'CycloneDX'
    components = sbom['components']
    sdk = next(c for c in components if c['name'] == 'raven-service-auth')
    assert sdk['version'] == '0.2.1' and sdk['hashes']
    assert any('version' not in c and c['properties'] for c in components)


def test_manifest_accepts_legacy_only_until_operator_flip(release, monkeypatch):
    from tools.release.export_app_repo import LEGACY_POLICY_ENV, LEGACY_PROVENANCE

    app, path, record, revision = release
    (app / PROVENANCE).unlink()
    (app / LEGACY_PROVENANCE).write_bytes(canonical(revision))
    (app / LEGACY_PROVENANCE).chmod(0o644)
    archive = path.parent / 'app-repo.tar'
    archive.unlink()
    monkeypatch.setenv(LEGACY_POLICY_ENV, '1')
    archive_app(app, archive)
    manifest = build_manifest(app, path, record['source_commit'], 'head')
    assert manifest['app_export']['source_revision_sha256'] == digest(canonical(revision))
    assert manifest['app_export']['tree_sha256'] == revision['tree_sha256']
    monkeypatch.setenv(LEGACY_POLICY_ENV, '0')
    with pytest.raises(ValueError, match='legacy JSON provenance refused'):
        build_manifest(app, path, record['source_commit'], 'head')
