#!/usr/bin/env python3
"""Bind a verified app export and OCI image archives to one frozen source commit."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import tarfile
from pathlib import Path

try:
    from .archive_app import verify_archive
    from .export_app_repo import canonical, digest, file_digest, verify_export
except ImportError:  # Direct script invocation.
    from archive_app import verify_archive
    from export_app_repo import canonical, digest, file_digest, verify_export


DIGEST = re.compile(r'sha256:[0-9a-f]{64}')


def oci_digest(archive: Path, expected: str, commit: str) -> str:
    """Check every referenced OCI blob, including platform config source labels."""
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
        names = [m.name for m in members]
        if len(names) != len(set(names)) or any(not (m.isfile() or m.isdir()) for m in members):
            raise ValueError('ambiguous OCI archive or nonphysical entry')
        index = json.load(tar.extractfile('index.json'))
        descriptors = index['manifests']
        if len(descriptors) != 1 or descriptors[0]['digest'] != expected:
            raise ValueError('OCI root digest mismatch')
        configs = []

        def visit(descriptor: dict) -> None:
            sha = descriptor['digest']
            if not DIGEST.fullmatch(sha):
                raise ValueError('invalid OCI descriptor digest')
            member = tar.getmember('blobs/sha256/' + sha.split(':')[1])
            with tar.extractfile(member) as content:
                actual = hashlib.file_digest(content, 'sha256').hexdigest()
            if 'sha256:' + actual != sha or descriptor['size'] != member.size:
                raise ValueError('OCI blob digest/size mismatch')
            if 'image.index' in descriptor['mediaType'] or 'manifest.list' in descriptor['mediaType']:
                for child in json.load(tar.extractfile(member))['manifests']:
                    visit(child)
            elif 'image.manifest' in descriptor['mediaType'] or 'manifest.v2' in descriptor['mediaType']:
                document = json.load(tar.extractfile(member))
                for child in [document['config'], *document['layers']]:
                    visit(child)
            elif 'image.config' in descriptor['mediaType'] or 'container.image' in descriptor['mediaType']:
                config = json.load(tar.extractfile(member))
                if config.get('os') == 'linux':
                    if config.get('config', {}).get('Labels', {}).get('org.opencontainers.image.revision') != commit:
                        raise ValueError('OCI source revision label mismatch')
                    if config.get('architecture') != 'amd64':
                        raise ValueError('release image must target linux/amd64')
                    configs.append(sha)

        visit(descriptors[0])
        if len(configs) != 1:
            raise ValueError('release requires one verified Linux image per archive')
        return configs[0]


def build_manifest(app: Path, images_path: Path, commit: str, alembic_head: str) -> dict:
    revision = verify_export(app)
    if revision['monorepo_commit'] != commit or revision['source_mode'] != 'git':
        raise ValueError('app/source commit mismatch or worktree review export')
    if not re.fullmatch(r'[A-Za-z0-9_]+', alembic_head):
        raise ValueError('expected exactly one Alembic head')
    record = json.loads(images_path.read_text())
    if record['source_commit'] != commit:
        raise ValueError('image/source commit mismatch')
    images = record['images']
    roles = [item['role'] for item in images]
    if len(roles) != len(set(roles)) or set(roles) not in ({'api', 'gateway'}, {'api', 'gateway', 'retrieval'}):
        raise ValueError('release must bind API/gateway and optional retrieval images')
    for item in images:
        archive = item['archive']
        if Path(archive).name != archive or not DIGEST.fullmatch(item['digest']):
            raise ValueError('invalid image archive/digest')
        path = images_path.parent / archive
        oci_digest(path, item['digest'], commit)
        if file_digest(path) != item['archive_sha256']:
            raise ValueError('image archive checksum mismatch')
    archive_sha256 = verify_archive(images_path.parent / 'app-repo.tar', revision)
    return {'schema': 'university-assistant-release/2', 'source_commit': commit, 'alembic_head': alembic_head,
            'app_export': {'tree_sha256': revision['tree_sha256'], 'archive': 'app-repo.tar', 'archive_sha256': archive_sha256, 'source_revision_sha256': digest((app / 'SOURCE-REVISION.json').read_bytes()),
                           'sbom_sha256': digest((app / 'SBOM.cdx.json').read_bytes())},
            'images': images, 'retrieval': 'included' if 'retrieval' in roles else 'unavailable: infrastructure/retrieval/Dockerfile absent'}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', type=Path, required=True)
    parser.add_argument('--images', type=Path, required=True)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--alembic-head', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    try:
        result = build_manifest(args.app, args.images, args.commit, args.alembic_head.read_text().strip())
    except (ValueError, KeyError, OSError, tarfile.TarError) as error:
        parser.exit(1, f'manifest refused: {error}\n')
    args.out.write_bytes(canonical(result))


if __name__ == '__main__':
    main()
