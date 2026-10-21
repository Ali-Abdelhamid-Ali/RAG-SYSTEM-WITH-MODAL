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


@pytest.mark.parametrize('snapshot', [False, True])
@pytest.mark.parametrize('pull_secret', ['', 'generation-registry'])
@pytest.mark.parametrize('gpu_fallback', [[], ['L4', 'L40S']])
def test_modal_registration_uses_supported_server_parameters_without_network(monkeypatch, approved_manifest, pull_secret, snapshot, gpu_fallback):
    import inspect
    import sys
    from types import SimpleNamespace

    import modal
    approved_manifest.write_text(approved_manifest.read_text().replace('memory_snapshot = false', f'memory_snapshot = {str(snapshot).lower()}'))
    if gpu_fallback:
        approved_manifest.write_text(approved_manifest.read_text() + '\ncold_start_policy = "min0-snapshot-wake"\n'
            'cold_start_approval_version = "fallback-1"\ngpu_fallback = ["L4", "L40S"]\n')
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
            assert args == (approved_manifest, '/app/infrastructure/modal/manifest.toml')
            return self
    class App:
        def __init__(self, name):
            recorded['app'] = name
        def server(self, **kwargs):
            recorded['server'] = kwargs
            def decorate(cls):
                assert '<locals>' not in cls.__qualname__
                assert cls.__name__ == ('SnapshotServer' if snapshot else 'Server')
                return cls
            return decorate
    monkeypatch.setitem(sys.modules, 'modal', SimpleNamespace(
        App=App, Image=SimpleNamespace(from_registry=from_registry),
        Secret=SimpleNamespace(from_name=lambda name: ('secret', name)),
        Volume=SimpleNamespace(from_name=lambda name: name),
        enter=lambda **kwargs: lambda f: f, exit=lambda: lambda f: f))
    module.build_app()
    assert recorded['image_ref'] == load_manifest().image_ref
    assert recorded['pull_options'] == ({'secret': ('secret', pull_secret)} if pull_secret else {})
    assert recorded['app'] == load_manifest().app_name
    server = recorded['server']
    assert server['gpu'] == (gpu_fallback or 'L4')
    assert server['name'] == 'Server'
    assert server['include_source'] is False
    assert server['volumes'] == {'/weights/medmo': 'medmo-model'}
    assert server['compute_region'] == server['routing_region'] == 'eu-west'
    assert server['min_containers'] == server['target_concurrency'] == server['max_concurrency'] == 1
    assert server['max_containers'] == 4 and server['unauthenticated'] is False
    assert server['enable_memory_snapshot'] is snapshot
    assert server.get('experimental_options', {}) == ({'enable_gpu_snapshot': True} if snapshot else {})


@pytest.mark.parametrize('snapshot', [False, True])
def test_real_sdk_registration_works_without_any_network(approved_manifest, snapshot):
    import subprocess
    import sys
    from pathlib import Path
    approved_manifest.write_text(approved_manifest.read_text().replace('memory_snapshot = false', f'memory_snapshot = {str(snapshot).lower()}'))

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
    assert result.stdout == ''  # deployment planning cannot emit container runtime markers


def test_fresh_container_import_retains_real_sdk_lifecycle():
    import subprocess
    import sys

    script = '''
import socket
from unittest.mock import patch
from modal._partial_function import _find_partial_methods_for_user_cls, _PartialFunctionFlags
def deny(*args, **kwargs):
    raise AssertionError("container import tried to connect")
with patch.object(socket.socket, "connect", deny):
    from scr.gpu_modal.query_path_inference.modal_server import Server, SnapshotServer
    assert not _find_partial_methods_for_user_cls(Server, _PartialFunctionFlags.ENTER_PRE_SNAPSHOT)
    assert set(_find_partial_methods_for_user_cls(Server, _PartialFunctionFlags.ENTER_POST_SNAPSHOT)) == {"start"}
    assert set(_find_partial_methods_for_user_cls(Server, _PartialFunctionFlags.EXIT)) == {"stop"}
    assert set(_find_partial_methods_for_user_cls(SnapshotServer, _PartialFunctionFlags.ENTER_PRE_SNAPSHOT)) == {"prepare_snapshot"}
    assert set(_find_partial_methods_for_user_cls(SnapshotServer, _PartialFunctionFlags.ENTER_POST_SNAPSHOT)) == {"start"}
    assert set(_find_partial_methods_for_user_cls(SnapshotServer, _PartialFunctionFlags.EXIT)) == {"stop"}
'''
    result = subprocess.run([sys.executable, '-c', script], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_generation_dockerfile_contains_only_the_reviewed_serving_sources():
    import shlex

    root = Path(__file__).resolve().parents[4]
    text = (root / 'scr/gpu_modal/query_path_inference/Dockerfile').read_text()
    assert text.startswith('FROM lmsysorg/sglang:v0.5.19-cu129@sha256:1173f6a57ac63209b1bfb054e6a7366896fd3df5539c809bbd6d332694e91d15\n')
    copies = [shlex.split(line)[1:] for line in text.splitlines() if line.startswith('COPY ')]
    sources = {source for copy in copies for source in copy[:-1] if not source.startswith('--')}
    from scr.gpu_modal.query_path_inference.image_build import COPY_FILES
    assert sources == COPY_FILES
    assert all((root / source).is_file() for source in sources)
    assert 'scr/gpu_modal/query_path_inference' not in sources
    assert 'pip install --no-cache-dir -r /tmp/requirements-generation.txt' in text
    assert 'USER 10001\n' in text and 'useradd --create-home --uid 10001 appuser' in text
    assert 'WORKDIR /app\n' in text and text.endswith('ENTRYPOINT []\n')
    assert 'HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1' in text
    # The image must ship main's loader, including additive policy fields.
    assert 'image_pull_secret: str' in (root / 'scr/gpu_modal/manifest.py').read_text()
    for source in sources:
        assert (root / source).exists()


def test_bootstrap_start_cannot_load_weights_or_start_generation(monkeypatch, approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    monkeypatch.setenv('ASSISTANT_MODAL_BOOTSTRAP', '1')
    monkeypatch.setattr(module, 'verify_model_content', lambda *a, **k: pytest.fail('bootstrap cannot load weights'))
    calls = []
    monkeypatch.setattr(module.subprocess, 'Popen', lambda args, **kwargs: calls.append((args, kwargs)))
    module.Server.start(SimpleNamespace())
    assert calls[0][0] == ['python', '-m', 'scr.gpu_modal.query_path_inference.bootstrap_http']
    options = module.server_options(QueryPathSettings.from_env({}), bootstrap=True)
    assert options['env']['ASSISTANT_MODAL_BOOTSTRAP'] == '1'
    with pytest.raises(ValueError, match='Modal URL'):
        module.server_options(QueryPathSettings.from_env({}))


def test_empty_url_without_bootstrap_refuses_server_start(monkeypatch, approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    monkeypatch.delenv('ASSISTANT_MODAL_BOOTSTRAP', raising=False)
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *a, **k: pytest.fail('cannot spawn'))
    with pytest.raises(ValueError, match='Modal URL'):
        module.Server.start(SimpleNamespace())


@pytest.mark.parametrize('method', ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'UNKNOWN'])
def test_bootstrap_http_always_refuses_without_echo_or_logs(method, capsys):
    from io import BytesIO

    from scr.gpu_modal.query_path_inference.bootstrap_http import BootstrapHandler

    class Socket:
        def __init__(self):
            self.response = BytesIO()
        def makefile(self, mode, *_):
            return BytesIO(f'{method} /private-canary HTTP/1.1\r\nHost: example\r\n\r\n'.encode())
        def sendall(self, data):
            self.response.write(data)

    connection = Socket()
    BootstrapHandler(connection, ('127.0.0.1', 1234), object())
    response = connection.response.getvalue()
    assert response.startswith(b'HTTP/1.0 503')
    assert b'Content-Length: 0' in response and response.endswith(b'\r\n\r\n')
    assert b'private-canary' not in response
    assert capsys.readouterr() == ('', '')
