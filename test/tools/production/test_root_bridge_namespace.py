"""Root is tooling; only an exported Press app discovers bridge packages."""
import tomllib
from pathlib import Path

from setuptools import find_namespace_packages

from tools.release.export_app_repo import export_app
from tools.release.legacy_bench import configure

ROOT = Path(__file__).resolve().parents[3]


def test_root_is_not_an_installable_frappe_app():
    config = tomllib.loads((ROOT / 'pyproject.toml').read_text())
    assert config['project']['name'] == 'rag-system-dev'
    assert config['project']['dependencies'] == []
    assert config['tool']['setuptools']['packages'] == []
    assert 'bench' not in config['tool']


def test_export_discovers_only_bridge_namespaces(tmp_path):
    app = tmp_path / 'app'
    export_app(ROOT, app, worktree=True)
    config = tomllib.loads((app / 'pyproject.toml').read_text())['tool']['setuptools']['packages']['find']
    packages = find_namespace_packages(where=str(app), include=config['include'])
    assert packages and {p.split('.')[0] for p in packages} == {'raven_chat_bridge', 'contracts'}
    assert not {'tests', 'vendor', 'deploy', 'scr'} & set(packages)
    assert {'vendor', 'deploy'} <= set(find_namespace_packages(where=str(app)))
    assert 'tests' not in set(find_namespace_packages(where=str(app)))


def test_legacy_discovery_requires_explicit_opt_in_and_can_be_removed(tmp_path, monkeypatch):
    import shutil

    import pytest
    shutil.copy2(ROOT / 'pyproject.toml', tmp_path / 'pyproject.toml')
    (tmp_path / 'bridge').mkdir()
    shutil.copy2(ROOT / 'bridge/pyproject.toml', tmp_path / 'bridge/pyproject.toml')
    original = (tmp_path / 'pyproject.toml').read_bytes()
    monkeypatch.delenv('RAVEN_BRIDGE_LEGACY_BENCH', raising=False)
    with pytest.raises(ValueError, match='RAVEN_BRIDGE_LEGACY_BENCH'):
        configure(tmp_path, True)
    assert (tmp_path / 'pyproject.toml').read_bytes() == original
    monkeypatch.setenv('RAVEN_BRIDGE_LEGACY_BENCH', '1')
    configure(tmp_path, True)
    config = tomllib.loads((tmp_path / 'pyproject.toml').read_text())
    assert config['tool']['bench']['app_name'] == config['project']['name'] == 'raven_chat_bridge'
    assert config['tool']['setuptools']['packages']['find']['where'] == ['bridge']
    configure(tmp_path, False)
    assert (tmp_path / 'pyproject.toml').read_bytes() == original
