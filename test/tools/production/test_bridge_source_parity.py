"""A generated release follows canonical bridge files, never a frozen old mirror."""
import hashlib
from pathlib import Path

import pytest

from tools.release.export_app_repo import SDK, SDK_SHA256, export_app, verify_export

ROOT = Path(__file__).resolve().parents[3]
BRIDGE = ROOT / 'bridge'


def test_export_runtime_matches_canonical_source_without_development_tests(tmp_path):
    app = tmp_path / 'app'
    export_app(ROOT, app, worktree=True)
    for directory in ('raven_chat_bridge', 'deploy'):
        for source in (BRIDGE / directory).rglob('*'):
            if source.is_file() and '__pycache__' not in source.parts and source.suffix != '.pyc':
                assert (app / source.relative_to(BRIDGE)).read_bytes() == source.read_bytes()
    assert not (app / 'tests').exists()
    assert hashlib.sha256((app / 'vendor' / SDK).read_bytes()).hexdigest() == SDK_SHA256
    assert not (app / 'vendor/raven_service_auth-0.1.1-py3-none-any.whl').exists()
    assert 'canonical' in (ROOT / 'BRIDGE_CANONICAL.md').read_text()


@pytest.mark.parametrize('change', ['drift', 'extra', 'removed'])
def test_parity_rejects_runtime_drift_extra_module_and_missing_assets(tmp_path, change):
    app = tmp_path / 'app'
    export_app(ROOT, app, worktree=True)
    target = app / 'raven_chat_bridge/hooks.py'
    if change == 'drift':
        target.write_bytes(target.read_bytes() + b'\n# drift\n')
    elif change == 'extra':
        (app / 'raven_chat_bridge/unreviewed.py').write_text('unexpected = True\n')
    else:
        (app / 'raven_chat_bridge/patches.txt').unlink()
    with pytest.raises(ValueError, match='digests/tree hash'):
        verify_export(app)


def dependency_code():
    text = (ROOT / 'infrastructure/raven_isolated/bootstrap.sh').read_text()
    return text.split("<<'PY_BRIDGE_DEPENDENCIES'\n", 1)[1].split('\nPY_BRIDGE_DEPENDENCIES', 1)[0]


def test_existing_marker_dependency_gate_accepts_current_and_refuses_missing_or_old(monkeypatch):
    import importlib.metadata
    import sys
    monkeypatch.setattr(sys, 'argv', ['dependency-gate', str(BRIDGE / 'pyproject.toml')])
    versions = {'openai': '3.35.1', 'starlette': '1.9.0', 'raven-service-auth': '0.2.0', 'pydantic': '2.12.0', 'cryptography': '50.0.2', 'websockets': '15.0.1', 'http-message-signatures': '2.0.1', 'requests': '2.32.0', 'redis': '7.1.0', 'typing_extensions': '4.16.0'}
    monkeypatch.setattr(importlib.metadata, 'version', lambda name: versions[name])
    exec(compile(dependency_code(), '<actual-bootstrap-dependency-gate>', 'exec'), {})
    versions['typing_extensions'] = '4.15.0'
    with pytest.raises(SystemExit, match='version constraint'):
        exec(compile(dependency_code(), '<actual-bootstrap-dependency-gate>', 'exec'), {})

    def missing(name):
        if name == 'typing_extensions':
            raise importlib.metadata.PackageNotFoundError(name)
        return versions[name]

    monkeypatch.setattr(importlib.metadata, 'version', missing)
    with pytest.raises(SystemExit, match='missing distribution'):
        exec(compile(dependency_code(), '<actual-bootstrap-dependency-gate>', 'exec'), {})
