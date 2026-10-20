#!/usr/bin/env python3
"""Build OCI archives from a Git snapshot; no registry credentials or writes."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

try:
    from .build_manifest import oci_digest
    from .build_wheelhouse import verify as verify_wheelhouse
    from .export_app_repo import ROOT, canonical, file_digest, git
except ImportError:
    from build_manifest import oci_digest
    from build_wheelhouse import verify as verify_wheelhouse
    from export_app_repo import ROOT, canonical, file_digest, git

DOCKERFILES = {'api': 'infrastructure/images/api.Dockerfile', 'gateway': 'scr/gpu_modal/gateway/Dockerfile',
               'retrieval': 'infrastructure/retrieval/Dockerfile',
               'generation': 'scr/gpu_modal/query_path_inference/Dockerfile'}


def run(*command: str, **kwargs) -> None:
    subprocess.run(command, check=True, **kwargs)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--wheelhouse', type=Path, help='verified retrieval wheels; defaults to the repository wheelhouse')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--role', action='append', choices=tuple(DOCKERFILES), help='build selected roles only; default: all')
    parser.add_argument('--python-base', help='reviewed python:3.12 base pinned by sha256; unnecessary for generation alone')
    parser.add_argument('--sbom-generator', required=True, help='reviewed BuildKit SBOM generator image pinned by sha256')
    args = parser.parse_args()
    roles = args.role or list(DOCKERFILES)
    if (set(roles) != {'generation'} or args.python_base) and not re.fullmatch(r'python:3\.12[\w.-]*@sha256:[0-9a-f]{64}', args.python_base or ''):
        parser.error('--python-base must pin the Python 3.12 base digest')
    if not re.fullmatch(r'[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}', args.sbom_generator):
        parser.error('--sbom-generator must pin the SBOM tool image digest')
    commit = git(args.repo, 'rev-parse', '--verify', f'{args.commit}^{{commit}}')
    args.out.mkdir(parents=True, exist_ok=True)
    if (args.out / 'images.json').exists():
        parser.error('image output already exists')
    with tempfile.TemporaryDirectory(prefix='rag-image-source-') as temporary:
        snapshot = Path(temporary)
        archive = snapshot / 'source.tar'
        run('git', '-C', str(args.repo), 'archive', '--format=tar', '--output', str(archive), commit)
        src = snapshot / 'src'
        src.mkdir()
        with tarfile.open(archive) as tar:
            tar.extractall(src, filter='data')
        if any(not (src / DOCKERFILES[role]).is_file() for role in roles):
            raise ValueError('required A0 image Dockerfile missing')
        # Generated wheels are absent from git archive. Bind external artifacts to
        # the committed lock before adding them to the isolated build context.
        if 'retrieval' in roles:
            wheelhouse = args.wheelhouse or args.repo / 'infrastructure/retrieval/wheelhouse'
            lock = src / 'infrastructure/retrieval/requirements-lock.txt'
            verify_wheelhouse(lock, wheelhouse)
            staged_wheels = src / 'infrastructure/retrieval/wheelhouse'
            if staged_wheels.exists():
                raise ValueError('wheelhouse must be a generated release input, not tracked source')
            shutil.copytree(wheelhouse, staged_wheels)
            verify_wheelhouse(lock, staged_wheels)
        images = []
        for role in dict.fromkeys(roles):
            dockerfile = DOCKERFILES[role]
            destination = args.out / f'{role}.oci.tar'
            metadata = args.out / f'{role}.build.json'
            tag = f'rag-assistant-generation:a0-{commit[:7]}' if role == 'generation' else f'rag-{role}:{commit}'
            build = ['docker', 'buildx', 'build', '--platform', 'linux/amd64', '--provenance=false',
                     *(['--build-arg', f'PYTHON_BASE={args.python_base}'] if role != 'generation' else []),
                     '--label', f'org.opencontainers.image.revision={commit}',
                     '--file', str(src / dockerfile), '--tag', tag]
            run(*build, '--attest', f'type=sbom,generator={args.sbom_generator}', '--metadata-file', str(metadata),
                '--output', f'type=oci,dest={destination.resolve()}', str(src))
            descriptor = json.loads(metadata.read_text())
            expected_config = oci_digest(destination, descriptor['containerimage.digest'], commit)
            images.append({'role': role, 'digest': descriptor['containerimage.digest'], 'archive': destination.name,
                           'archive_sha256': file_digest(destination), 'local_tag': tag})
            # Classic Docker stores cannot load an OCI index with SBOM attestations.
            # Export the cached build to that store and prove the tested config is
            # exactly the platform config in the distributable OCI artifact.
            run(*build, '--sbom=false', '--load', str(src))
            actual_config = subprocess.check_output(['docker', 'image', 'inspect', tag, '--format', '{{.Id}}'], text=True).strip()
            if actual_config != expected_config:
                raise ValueError('smoke image config differs from the bound OCI artifact')
            if role == 'api':
                run('make', '-C', str(src), '--no-print-directory', 'image-smoke', f'IMAGE={tag}')
                head = subprocess.check_output(['docker', 'run', '--rm', '--network', 'none', '--read-only',
                                               '--entrypoint', 'alembic', tag, 'heads'], text=True)
                match = re.fullmatch(r'([A-Za-z0-9_]+) \(head\)\s*', head)
                if not match:
                    raise ValueError('API must report one Alembic head')
                (args.out / 'alembic-head.txt').write_text(match[1] + '\n')
            elif role == 'gateway':
                run('docker', 'run', '--rm', '--network', 'none', '--read-only', '--entrypoint', 'python', tag,
                    '-c', 'import scr.runner.gateway_app; import scr.gpu_modal.gateway.app; print("gateway_import_smoke_ok")')
            elif role == 'generation':
                run('docker', 'run', '--rm', '--network', 'none', '--read-only',
                    '--env', 'PYTHONDONTWRITEBYTECODE=1',
                    '--volume', f'{src / "infrastructure/modal/manifest.toml"}:/app/infrastructure/modal/manifest.toml:ro',
                    '--entrypoint', 'python', tag, '-c',
                    'from scr.gpu_modal.manifest import load_manifest; '
                    'import scr.gpu_modal.query_path_inference.deployment; '
                    'import scr.gpu_modal.query_path_inference.generation_http; '
                    'load_manifest().validate(); print("generation_import_smoke_ok")')
        (args.out / 'images.json').write_bytes(canonical({'source_commit': commit, 'images': images}))


if __name__ == '__main__':
    main()
