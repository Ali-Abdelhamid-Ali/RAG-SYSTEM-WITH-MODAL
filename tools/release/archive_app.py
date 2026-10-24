#!/usr/bin/env python3
"""Create a deterministic physical app archive after export verification."""
from __future__ import annotations

import argparse
import tarfile
from pathlib import Path

try:
    from .export_app_repo import digest, file_digest, provenance_bytes, provenance_name, safe_path, verify_export
except ImportError:
    from export_app_repo import digest, file_digest, provenance_bytes, provenance_name, safe_path, verify_export


def archive_app(app: Path, out: Path) -> None:
    verify_export(app)
    if out.exists():
        raise ValueError('archive already exists')
    with tarfile.open(out, mode='x', format=tarfile.PAX_FORMAT) as tar:
        for path in sorted(app.rglob('*')):
            info = tar.gettarinfo(str(path), arcname=path.relative_to(app).as_posix())
            info.uid = info.gid = 0
            info.uname = info.gname = ''
            if path.is_file():
                with path.open('rb') as source:
                    tar.addfile(info, source)
            else:
                tar.addfile(info)


def verify_archive(archive: Path, revision: dict) -> str:
    expected = {item['path']: item for item in revision['files']}
    with tarfile.open(archive) as tar:
        members = tar.getmembers()
        names = [m.name for m in members]
        metadata = provenance_name(names)
        source = provenance_bytes(revision, metadata)
        expected[metadata] = {'sha256': digest(source), 'bytes': len(source), 'mode': '0644'}
        files = {m.name for m in members if m.isfile()}
        directories = {parent.as_posix() for name in expected for parent in Path(name).parents if parent != Path('.')}
        if len(names) != len(set(names)) or files != set(expected):
            raise ValueError('app archive file set mismatch')
        for member in members:
            safe_path(member.name)
            if member.isdir():
                if member.name not in directories or member.mode != 0o755:
                    raise ValueError('app archive directory mismatch')
                continue
            if not member.isfile():
                raise ValueError('app archive contains links or special files')
            entry = expected[member.name]
            if (member.size != entry['bytes'] or f'{member.mode:04o}' != entry['mode']
                    or digest(tar.extractfile(member).read()) != entry['sha256']):
                raise ValueError('app archive differs from the verified export')
    return file_digest(archive)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    archive_app(args.app, args.out)
