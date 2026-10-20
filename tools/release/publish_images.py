#!/usr/bin/env python3
"""Optional private-registry copy of verified OCI artifacts, preserving digests.

Called only by the tag workflow behind RELEASE_PUSH_IMAGES=true. Credentials
arrive in environment variables and are written to a private temporary authfile;
no token or password is passed on the command line or printed.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

try:
    from .build_manifest import oci_digest
    from .export_app_repo import canonical, file_digest
except ImportError:
    from build_manifest import oci_digest
    from export_app_repo import canonical, file_digest


def publish(directory: Path) -> None:
    if os.environ.get('RELEASE_PUSH_IMAGES') != 'true':
        raise ValueError('registry copy is disabled')
    namespace = os.environ['RELEASE_REGISTRY']
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]*(?::[0-9]+)?/[a-z0-9][a-z0-9/_-]*', namespace):
        raise ValueError('registry must be an explicit hostname/namespace')
    host = namespace.split('/')[0]
    if '.' not in host or host in {'docker.io', 'index.docker.io', 'registry-1.docker.io'}:
        raise ValueError('an explicit private registry hostname is required')
    manifest = json.loads((directory / 'release-manifest.json').read_text())
    # Validate every image before the first registry write.
    for image in manifest['images']:
        archive = image['archive']
        if Path(archive).name != archive or image['role'] not in {'api', 'gateway', 'retrieval', 'generation'}:
            raise ValueError('invalid image archive/role')
        path = directory / archive
        oci_digest(path, image['digest'], manifest['source_commit'])
        if file_digest(path) != image['archive_sha256']:
            raise ValueError('archive checksum mismatch')
    credentials = f"{os.environ['RELEASE_REGISTRY_USER']}:{os.environ['RELEASE_REGISTRY_PASSWORD']}".encode()
    with tempfile.TemporaryDirectory(prefix='rag-registry-') as temporary:
        authfile = Path(temporary) / 'auth.json'
        authfile.write_bytes(canonical({'auths': {host: {'auth': base64.b64encode(credentials).decode()}}}))
        authfile.chmod(0o600)
        published = []
        for image in manifest['images']:
            tag = (f"rag-assistant-generation:a0-{manifest['source_commit'][:7]}" if image['role'] == 'generation'
                   else f"rag-{image['role']}:{manifest['source_commit']}")
            destination = f"{namespace}/{tag}"
            receipt = Path(temporary) / 'digest.txt'
            subprocess.run(['skopeo', 'copy', '--all', '--preserve-digests', '--authfile', str(authfile), '--digestfile', str(receipt),
                            'oci-archive:' + str(directory / image['archive']), 'docker://' + destination], check=True)
            if receipt.read_text().strip() != image['digest']:
                raise ValueError('registry changed the bound image digest')
            published.append({'role': image['role'], 'ref': destination, 'digest': image['digest']})
        (directory / 'published-images.json').write_bytes(canonical({'source_commit': manifest['source_commit'], 'images': published}))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--release', type=Path, required=True)
    args = parser.parse_args()
    publish(args.release)
