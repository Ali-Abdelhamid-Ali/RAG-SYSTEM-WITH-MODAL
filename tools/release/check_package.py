#!/usr/bin/env python3
"""Build and inspect app wheel/sdist without resolving runtime dependencies."""
from __future__ import annotations

import argparse
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

try:
    from .export_app_repo import SDK, provenance_name, verify_export
except ImportError:
    from export_app_repo import SDK, provenance_name, verify_export


def check_package(app: Path, out: Path) -> None:
    verify_export(app)
    out.mkdir(parents=True, exist_ok=True)
    for method in ('build_wheel', 'build_sdist'):
        subprocess.run([sys.executable, '-c', f'import setuptools.build_meta as b; import sys; b.{method}(sys.argv[1])', str(out.resolve())],
                       cwd=app, check=True)
    with zipfile.ZipFile(next(out.glob('*.whl'))) as wheel:
        names = wheel.namelist()
        if 'raven_chat_bridge/hooks.py' not in names or any(not (name.startswith(('raven_chat_bridge/', 'contracts/assistant_v2/')) or '.dist-info/' in name) for name in names):
            raise ValueError('wheel package boundary violated')
    with tarfile.open(next(out.glob('*.tar.gz'))) as tar:
        members = tar.getmembers()
        if any(not (m.isfile() or m.isdir()) for m in members):
            raise ValueError('sdist contains nonphysical entries')
        names = {m.name.split('/', 1)[1] for m in members if '/' in m.name}
        required = {'vendor/' + SDK, provenance_name(names), 'SBOM.cdx.json', 'raven_chat_bridge/patches.txt'}
        if not required <= names or any(n.startswith(('scr/', 'infrastructure/', '.env')) for n in names):
            raise ValueError('sdist package boundary violated')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    check_package(args.app, args.out)
