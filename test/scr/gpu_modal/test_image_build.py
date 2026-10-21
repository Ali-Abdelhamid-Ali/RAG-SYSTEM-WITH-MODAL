"""The Modal upload is a reviewed set, independent of checkout debris."""
from dataclasses import replace

import pytest

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.query_path_inference import image_build as build


def native_manifest(**changes):
    return replace(load_manifest(), image_source='modal_build', image_ref='', image_digest='', image_pull_secret='',
                   **{**build.image_pins(), **changes})


@pytest.mark.parametrize('field', ['image_ref', 'image_digest', 'image_pull_secret'])
def test_native_refuses_every_registry_field(field):
    with pytest.raises(ValueError, match='requires empty'):
        replace(native_manifest(), **{field: 'a' * 64}).validate()


@pytest.mark.parametrize('field', build.PIN_FIELDS)
@pytest.mark.parametrize('value', ['', 'x' * 64, 'a' * 63, None])
def test_native_requires_each_valid_pin(field, value):
    with pytest.raises(ValueError):
        native_manifest(**{field: value}).require_ready()


@pytest.mark.parametrize('field', build.PIN_FIELDS)
def test_registry_refuses_native_pins(field):
    with pytest.raises(ValueError, match='registry requires empty'):
        replace(load_manifest(), **{field: 'a' * 64}).validate()


def test_native_and_registry_ready_and_default_source():
    from scr.gpu_modal.manifest import DeploymentManifest
    assert DeploymentManifest.__dataclass_fields__['image_source'].default == 'modal_build'
    load_manifest().require_ready()
    native_manifest().require_ready()
    with pytest.raises(ValueError, match='image_source'):
        replace(load_manifest(), image_source='docker').validate()


def test_build_identity_binds_all_three_pins_and_preserves_registry_wire():
    manifest = native_manifest()
    assert manifest.image_digest == '' and len(manifest.runtime_image_digest) == 64
    assert load_manifest().runtime_image_digest == load_manifest().image_digest
    for field in build.PIN_FIELDS:
        assert replace(manifest, **{field: 'e' * 64}).runtime_image_digest != manifest.runtime_image_digest


def checkout_copy(tmp_path):
    root = tmp_path / 'source'
    for relative in build.COPY_FILES | {build.DOCKERFILE}:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((build.ROOT / relative).read_bytes())
        target.chmod((build.ROOT / relative).stat().st_mode & 0o7777)
    return root


def test_staging_is_exact_deterministic_and_ignores_unlisted_files(tmp_path):
    root = checkout_copy(tmp_path)
    pins = build.image_pins(root)
    # Even plausible serving filenames cannot silently become COPY inputs.
    for name in ('.git/config', '.env', 'weights/model.bin', '.cache/token', build.PACKAGE + 'secret.py',
                 build.PACKAGE + '__pycache__/config.pyc'):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('excluded synthetic canary')
    assert build.image_pins(root) == pins
    for name in ('first', 'second'):
        destination = tmp_path / name
        destination.mkdir()
        context, recipe = build.stage_context(native_manifest(**pins), destination, root)
        assert {p.relative_to(context).as_posix() for p in context.rglob('*') if p.is_file()} == build.COPY_FILES
        assert not recipe.is_relative_to(context)
        build.verify_context(native_manifest(**pins), context, recipe)


@pytest.mark.parametrize('change', ['content', 'mode', 'extra', 'symlink', 'recipe'])
def test_staged_mutation_is_refused(tmp_path, change):
    manifest = native_manifest()
    context, recipe = build.stage_context(manifest, tmp_path)
    path = context / build.REQUIREMENTS
    if change == 'content':
        path.write_text('modified')
    elif change == 'mode':
        path.chmod(0o755)
    elif change == 'extra':
        (context / '.env').write_text('synthetic')
    elif change == 'symlink':
        path.unlink()
        path.symlink_to(build.ROOT / build.REQUIREMENTS)
    else:
        recipe.write_text(recipe.read_text().replace('USER 10001', 'USER 0'))
    with pytest.raises(ValueError):
        build.verify_context(manifest, context, recipe)


def test_staging_refuses_unreviewed_copy_base_symlinks_and_stale_pins(tmp_path):
    root = checkout_copy(tmp_path)
    recipe = root / build.DOCKERFILE
    original = recipe.read_text()
    for text in (original + '\nCOPY . /app\n', original.replace('@sha256:', ':unpinned-')):
        recipe.write_text(text)
        with pytest.raises(ValueError):
            build.image_pins(root)
    recipe.write_text(original)
    path = root / build.REQUIREMENTS
    path.unlink()
    path.symlink_to(build.ROOT / build.REQUIREMENTS)
    with pytest.raises(ValueError, match='symlinks'):
        build.image_pins(root)
    path.unlink()
    path.write_text('stale source')
    destination = tmp_path / 'stage'
    destination.mkdir()
    with pytest.raises(ValueError, match='pins mismatch'):
        build.stage_context(native_manifest(), destination, root)


def test_native_deployment_constructs_image_from_staged_inputs_only(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    from scr.gpu_modal.query_path_inference import deployment

    manifest = native_manifest()
    context, recipe = build.stage_context(manifest, tmp_path)
    monkeypatch.setattr(deployment, 'load_manifest', lambda: manifest)
    monkeypatch.setenv(build.CONTEXT_ENV, str(context))
    monkeypatch.setenv(build.DOCKERFILE_ENV, str(recipe))
    calls = {}
    class Image:
        def add_local_file(self, *args, **kwargs):
            assert kwargs == {'copy': False}
            calls['mount'] = args
            return self
    def from_dockerfile(path, **kwargs):
        calls['recipe'], calls['options'] = path, kwargs
        assert set(p.relative_to(context).as_posix() for p in context.rglob('*') if p.is_file()) == build.COPY_FILES
        return Image()
    class App:
        def __init__(self, name):
            calls['app'] = name
        def server(self, **kwargs):
            calls['server'] = kwargs
            return lambda cls: cls
    monkeypatch.setitem(sys.modules, 'modal', SimpleNamespace(App=App, Image=SimpleNamespace(from_dockerfile=from_dockerfile),
        Volume=SimpleNamespace(from_name=lambda name: name), enter=lambda: lambda f: f, exit=lambda: lambda f: f))
    deployment.build_app()
    assert calls['recipe'] == recipe
    assert calls['options'] == {'context_dir': context, 'ignore': []}
    assert calls['server']['include_source'] is False
    assert calls['server']['volumes'] == {'/weights/medmo': 'medmo-model'}
    (context / '.env').write_text('synthetic')
    with pytest.raises(ValueError, match='extra inputs'):
        deployment.build_app()
    monkeypatch.delenv(build.CONTEXT_ENV)
    with pytest.raises(ValueError, match='staged by prepare2'):
        deployment.build_app()


def test_native_real_sdk_registration_is_offline(monkeypatch, tmp_path, approved_manifest):
    import subprocess
    import sys

    manifest = native_manifest()
    text = approved_manifest.read_text().replace('image_source = "registry"', 'image_source = "modal_build"')
    for field in ('image_ref', 'image_digest', 'image_pull_secret', *build.PIN_FIELDS):
        import re
        text = re.sub(r'^' + field + r' = .*$', field + ' = "' + getattr(manifest, field) + '"', text, flags=re.M)
    approved_manifest.write_text(text)
    context, recipe = build.stage_context(manifest, tmp_path)
    monkeypatch.setenv(build.CONTEXT_ENV, str(context))
    monkeypatch.setenv(build.DOCKERFILE_ENV, str(recipe))
    script = """
from unittest.mock import patch
import socket
def deny(*args, **kwargs):
    raise AssertionError('registration must remain offline')
with patch.object(socket.socket, 'connect', deny):
    from scr.gpu_modal.query_path_inference.deployment import build_app
    assert build_app().name == 'university-assistant-generation-prod'
"""
    result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
