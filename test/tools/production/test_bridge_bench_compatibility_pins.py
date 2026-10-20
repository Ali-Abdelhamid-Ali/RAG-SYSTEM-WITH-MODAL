"""Preserve native bench pins in both app metadata and the physical Press export."""
import ast
import tomllib

import pytest
from packaging.requirements import Requirement

from tools.release.export_app_repo import ROOT, SDK, SDK_SHA256, app_pyproject, export_app

PINS = {'openai': '3.35.1', 'starlette': '1.9.0', 'http-message-signatures': '2.0.1'}


def setup_requirements():
    tree = ast.parse((ROOT / 'bridge/setup.py').read_text())
    call = next(node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'setup')
    return ast.literal_eval(next(keyword.value for keyword in call.keywords if keyword.arg == 'install_requires'))


def validate(values):
    requirements = [Requirement(value) for value in values]
    assert len({req.name for req in requirements}) == len(requirements)
    for name, version in PINS.items():
        req = next(req for req in requirements if req.name == name)
        assert str(req.specifier) == '==' + version
        assert req.url is None and req.marker is None and not req.extras
    sdk = next(req for req in requirements if req.name == 'raven-service-auth')
    assert sdk.url.endswith(f'{SDK}#sha256={SDK_SHA256}')
    return {str(req) for req in requirements if req.name in {*PINS, 'raven-service-auth'}}


def test_nested_setup_and_physical_export_keep_bench_and_sdk_pins(tmp_path):
    source = tomllib.loads((ROOT / 'bridge/pyproject.toml').read_text())['project']['dependencies']
    target = tmp_path / 'app'
    export_app(ROOT, target, worktree=True)
    exported = tomllib.loads((target / 'pyproject.toml').read_text())['project']['dependencies']
    assert validate(source) == validate(setup_requirements()) == validate(exported)
    assert exported == source


@pytest.mark.parametrize('replacement', ['openai>=3.35.1', 'openai==3.34.0', "openai==3.35.1; extra == 'optional'", ''])
def test_export_refuses_missing_or_weakened_bench_pin(replacement):
    raw = (ROOT / 'bridge/pyproject.toml').read_bytes().replace(b'openai==3.35.1', replacement.encode())
    with pytest.raises(ValueError, match='reviewed bench pin'):
        app_pyproject(raw)


def test_backend_image_and_shared_sdk_do_not_install_bench_packages():
    build = (ROOT / 'infrastructure/production/compose.build.yml').read_text()
    assert 'dockerfile: infrastructure/raven_isolated/api.Dockerfile' in build
    docker = (ROOT / 'infrastructure/raven_isolated/api.Dockerfile').read_text()
    assert 'COPY scr/shared /tmp/raven-service-auth' in docker
    assert not any('pyproject.toml' in line or 'bridge/' in line for line in docker.splitlines() if line.startswith(('COPY ', 'RUN ')))
    shared = tomllib.loads((ROOT / 'scr/shared/pyproject.toml').read_text())['project']['dependencies']
    assert not ({Requirement(value).name for value in shared} & {'openai', 'starlette'})
