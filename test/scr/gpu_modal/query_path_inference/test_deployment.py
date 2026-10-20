from pathlib import Path
from types import SimpleNamespace

import pytest

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.query_path_inference import deployment as module
from scr.gpu_modal.query_path_inference.config import QueryPathSettings


def test_serving_parameters_match_the_single_manifest():
    settings = QueryPathSettings.from_env({})
    options = module.server_options(settings)
    assert (options['min_containers'], options['max_containers'], options['buffer_containers']) == (1, 4, 0)
    assert options['target_concurrency'] == options['max_concurrency'] == 1
    assert options['compute_region'] == options['routing_region'] == 'eu-west'
    assert options['gpu'] == 'L4' and options['unauthenticated'] is False
    assert options['startup_timeout'] == 900
    assert options['cpu'] == (0.125, 4) and options['memory'] == (128, 32768)
    assert settings.verify_medmo_content is True
    assert all('SECRET' not in k and 'TOKEN_ID' not in k for k in options['env'])


@pytest.mark.parametrize('changes', [dict(min_containers=0), dict(max_containers=1), dict(buffer_containers=1),
                                    dict(allow_scale_to_zero=True, min_containers=0), dict(verify_medmo_content=False),
                                    dict(medmo_content_manifest_sha256='a'*64), dict(enable_memory_snapshot=True),
                                    dict(startup_timeout_seconds=901), dict(request_timeout_seconds=700)])
def test_unreviewed_settings_are_refused(changes):
    with pytest.raises(ValueError):
        module.server_options(QueryPathSettings.from_env({}).model_copy(update=changes))


def test_legacy_modal_retrieval_diagnostic_is_refused():
    with pytest.raises(ValueError, match='not deployed'):
        module.diagnostic_options(QueryPathSettings())


def test_content_verification_and_http_start_share_startup_deadline(monkeypatch):
    ticks = iter([100.0, 400.0])
    monkeypatch.setattr(module.time, 'monotonic', lambda: next(ticks))
    events = []
    def verify(*args, **kwargs):
        assert kwargs['deadline'] == 1000.0
        assert kwargs['expected_sha256'] == load_manifest().content_manifest_sha256
        events.append('verified')
    monkeypatch.setattr(module, 'verify_model_content', verify)
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *a, **k: events.append('spawn') or object())
    monkeypatch.setattr(module, 'wait_for_server', lambda process, port, timeout, **kwargs: events.append(timeout))
    module.Server.start(SimpleNamespace())
    assert events == ['verified', 'spawn', 600.0]


def test_content_failure_prevents_http_process(monkeypatch):
    def fail(*a, **k):
        raise RuntimeError('content mismatch')
    monkeypatch.setattr(module, 'verify_model_content', fail)
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not start HTTP'))
    with pytest.raises(RuntimeError, match='content mismatch'):
        module.Server.start(SimpleNamespace())


def test_no_retrieval_volume_or_models_in_generation_deployment():
    text = Path(module.__file__).read_text()
    assert 'rag-models' not in text and 'build_local_query_providers' not in text
    assert load_manifest().plan()['routes'] == ['/v1/chat/completions']


@pytest.mark.parametrize('key', ['compute_region', 'routing_region', 'workspace', 'modal_url'])
def test_unset_residency_and_account_refuse_registration(approved_manifest, key):
    text = approved_manifest.read_text()
    import re
    approved_manifest.write_text(re.sub(rf'^{key} = .*$', f'{key} = ""', text, flags=re.M))
    with pytest.raises(ValueError):
        module.build_app()


@pytest.mark.parametrize('pull_secret', ['', 'generation-registry'])
def test_modal_registration_uses_supported_server_parameters_without_network(monkeypatch, approved_manifest, pull_secret):
    import inspect
    import sys
    from types import SimpleNamespace

    import modal
    allowed = set(inspect.signature(modal.App.server).parameters)
    options = module.server_options(QueryPathSettings.from_env({}))
    assert set(options) <= allowed
    recorded = {}
    if pull_secret:
        approved_manifest.write_text(approved_manifest.read_text().replace(
            'docker.io/university', 'ghcr.io/bdcbiz').replace(
            'image_pull_secret = ""', f'image_pull_secret = "{pull_secret}"'))
    def from_registry(ref, **kwargs):
        recorded['image_ref'] = ref
        recorded['pull_options'] = kwargs
        return Image()
    class Image:
        def add_local_file(self, *args, **kwargs):
            assert kwargs['copy'] is False
            return self
    class App:
        def __init__(self, name):
            recorded['app'] = name
        def server(self, **kwargs):
            recorded['server'] = kwargs
            def decorate(cls):
                assert '<locals>' not in cls.__qualname__
                return cls
            return decorate
    monkeypatch.setitem(sys.modules, 'modal', SimpleNamespace(
        App=App, Image=SimpleNamespace(from_registry=from_registry),
        Secret=SimpleNamespace(from_name=lambda name: ('secret', name)),
        Volume=SimpleNamespace(from_name=lambda name: name),
        enter=lambda: lambda f: f, exit=lambda: lambda f: f))
    module.build_app()
    assert recorded['image_ref'] == load_manifest().image_ref
    assert recorded['pull_options'] == ({'secret': ('secret', pull_secret)} if pull_secret else {})
    assert recorded['app'] == load_manifest().app_name
    server = recorded['server']
    assert server['name'] == 'Server'
    assert server['volumes'] == {'/weights/medmo': 'medmo-model'}
    assert server['compute_region'] == server['routing_region'] == 'eu-west'
    assert server['min_containers'] == server['target_concurrency'] == server['max_concurrency'] == 1
    assert server['max_containers'] == 4 and server['unauthenticated'] is False


def test_real_sdk_registration_works_without_any_network():
    import subprocess
    import sys
    from pathlib import Path

    script = '''
import socket
from unittest.mock import patch
def deny(*args, **kwargs):
    raise AssertionError("offline registration tried to connect")
with patch.object(socket.socket, "connect", deny):
    from scr.gpu_modal.query_path_inference.deployment import build_app
    application = build_app()
    assert application.name == "university-assistant-generation-prod"
'''
    root = Path(__file__).resolve().parents[4]
    result = subprocess.run([sys.executable, '-c', script], cwd=root, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
