"""Protect the reviewed native bench without coupling FastAPI to its pins."""
import ast
from pathlib import Path
import tomllib
from packaging.requirements import Requirement
import pytest
ROOT=Path(__file__).resolve().parents[3]
PINS={'openai':'3.35.1','starlette':'1.9.0'}

def setup_requirements():
    tree=ast.parse((ROOT/'bridge/setup.py').read_text())
    call=next(n for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name) and n.func.id=='setup')
    return ast.literal_eval(next(k.value for k in call.keywords if k.arg=='install_requires'))

def validate(values):
    requirements=[Requirement(value) for value in values]
    assert len(requirements)==8 and len({req.name for req in requirements})==8
    for name,version in PINS.items():
        req=next(req for req in requirements if req.name==name)
        assert str(req.specifier)=='=='+version and req.url is None and req.marker is None and not req.extras
    return {str(req) for req in requirements}

def test_all_three_packaging_contracts_match():
    root=tomllib.loads((ROOT/'pyproject.toml').read_text())['project']['dependencies']
    nested=tomllib.loads((ROOT/'bridge/pyproject.toml').read_text())['project']['dependencies']
    assert validate(root)==validate(nested)==validate(setup_requirements())

@pytest.mark.parametrize('replacement',['openai>=3.35.1','openai==3.34.0','openai==3.35.1; extra == "optional"'])
def test_pin_contract_rejects_drift(replacement):
    values=setup_requirements()
    values=[replacement if value=='openai==3.35.1' else value for value in values]
    with pytest.raises(AssertionError):validate(values)

def test_api_image_does_not_install_bridge_metadata():
    build=(ROOT/'infrastructure/production/compose.build.yml').read_text()
    assert 'dockerfile: infrastructure/raven_isolated/api.Dockerfile' in build
    docker=(ROOT/'infrastructure/raven_isolated/api.Dockerfile').read_text()
    assert 'pip install --no-cache-dir -r /tmp/requirements-api.txt -r /tmp/requirements-chat.txt /tmp/raven-service-auth' in docker
    assert 'COPY scr/shared /tmp/raven-service-auth' in docker
    assert not any('pyproject.toml' in line or 'bridge/' in line for line in docker.splitlines() if line.startswith(('COPY ','RUN ')))
    shared=tomllib.loads((ROOT/'scr/shared/pyproject.toml').read_text())['project']['dependencies']
    assert not ({Requirement(value).name for value in shared}&PINS.keys())
