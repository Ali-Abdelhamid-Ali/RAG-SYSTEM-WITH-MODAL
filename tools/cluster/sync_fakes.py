"""Stage LOAD-owned sources for Kustomize's default LoadRestrictionsRootOnly."""
from __future__ import annotations

import ast
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[2]
# Contract paths relative to infrastructure/k8s/components/local:
SOURCES = ('../../../../tools/load/fakes/fake_frappe.py',
           '../../../../tools/load/fakes/fake_modal.py')


def sync(root: Path = ROOT) -> None:
    component = root / 'infrastructure/k8s/components/local'
    checked = []
    for relative in SOURCES:
        candidate = component / relative
        source = candidate.resolve()
        expected = root.resolve() / 'tools/load/fakes'
        if candidate.is_symlink() or not source.is_relative_to(expected) or not source.is_file():
            raise ValueError('LOAD source missing; merge LOAD lane first')
        payload = source.read_text()
        ast.parse(payload)
        if 'LOAD_PLACEHOLDER' in payload:
            raise ValueError('LOAD source is still a placeholder')
        checked.append((source, component / 'fakes' / source.name))
    for source, target in checked:
        if not target.exists() or target.read_bytes() != source.read_bytes():
            shutil.copyfile(source, target)
    print('FAKES SYNC: PASS (LOAD sources preserved)')


if __name__ == '__main__':
    try:
        sync()
    except (OSError, ValueError, SyntaxError):
        raise SystemExit('FAKES SYNC: FAIL (merge valid LOAD sources before platform/app)') from None
