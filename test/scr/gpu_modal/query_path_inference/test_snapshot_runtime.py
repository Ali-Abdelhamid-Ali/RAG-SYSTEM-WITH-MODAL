"""No GPUs, engine processes or network; exercise clean capture and fresh restore."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.query_path_inference import deployment, generation_http, snapshot_runtime
from scr.gpu_modal.query_path_inference.config import QueryPathSettings


@pytest.fixture
def snapshot_policy(approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace('memory_snapshot = false', 'memory_snapshot = true'))
    return load_manifest()


@pytest.fixture
def fake_engine(monkeypatch, snapshot_policy):
    events = []
    process = SimpleNamespace(pid=4321, poll=lambda: None)
    monkeypatch.setattr(snapshot_runtime, 'verify_model_content', lambda *a, **k: events.append('verify'))
    monkeypatch.setattr(snapshot_runtime, 'prepare_vision_overlay', lambda *a: events.append('overlay'))
    def spawn(command, **kwargs):
        assert command[command.index('--host') + 1] == '127.0.0.1'
        assert '--enable-memory-saver' in command and '--enable-weights-cpu-backup' in command
        assert '--disable-radix-cache' in command and '--enable-log-requests' not in command
        assert '--quantization' not in command  # checkpoint auto, no unverified FP8 override
        assert kwargs['env']['TORCHINDUCTOR_COMPILE_THREADS'] == '1'
        assert not any(k.startswith(('MODAL_', 'ASSISTANT_')) for k in kwargs['env'])
        assert kwargs['stdout'] is kwargs['stderr'] is snapshot_runtime.subprocess.DEVNULL
        events.append('spawn')
        return process
    monkeypatch.setattr(snapshot_runtime.subprocess, 'Popen', spawn)
    monkeypatch.setattr(snapshot_runtime, 'wait_for_server', lambda *a, **k: events.append('healthy'))
    monkeypatch.setattr(snapshot_runtime, 'stop_server_process', lambda p: events.append('stop') if p else None)
    class Client:
        def __enter__(self):
            events.append('client_open')
            return self
        def __exit__(self, *_):
            events.append('client_closed')
        def post(self, url, *, json, timeout):
            assert json == {} and 0 < timeout <= snapshot_policy.startup_timeout
            assert url.startswith('http://127.0.0.1:8000/')
            events.append(url.rsplit('/', 1)[1])
            return httpx.Response(200)
    monkeypatch.setattr(snapshot_runtime.httpx, 'Client', lambda **kwargs: Client())
    return snapshot_runtime.SnapshotEngine(snapshot_policy, QueryPathSettings.from_env({})), events


def test_clean_capture_offloads_and_restore_never_launches_or_loads_again(fake_engine, snapshot_policy):
    engine, events = fake_engine
    try:
        engine.prepare()
        assert events == ['verify', 'overlay', 'spawn', 'healthy', 'client_open', 'release_memory_occupation', 'client_closed']
        # No transport, client, request or execution receipt is stored on engine.
        assert set(vars(engine)) == {'manifest', 'settings', 'directory', 'process'}
        engine.resume(snapshot_policy, deadline=snapshot_runtime.time.monotonic() + 30)
        assert events[-4:] == ['client_open', 'resume_memory_occupation', 'client_closed', 'healthy']
        assert events.count('spawn') == events.count('verify') == 1
        directory = engine.directory
    finally:
        engine.close()
    assert not directory.exists() and events[-1] == 'stop'


@pytest.mark.parametrize('variable', ['MODAL_PROXY_TOKEN', 'MODAL_PROXY_TOKEN_FILE', 'MODAL_TOKEN_ID',
    'MODAL_TOKEN_SECRET', 'GATEWAY_API_KEY', 'ASSISTANT_EXECUTION_AUDIT_FD', 'MEDMO_SERVER_URL'])
def test_misplaced_credentials_refused_before_capture(monkeypatch, fake_engine, variable, capsys):
    engine, events = fake_engine
    monkeypatch.setenv(variable, 'synthetic-private-canary')
    with pytest.raises(ValueError, match='cannot enter a model snapshot'):
        engine.prepare()
    assert events == []
    assert 'synthetic-private-canary' not in str(capsys.readouterr())


def test_restore_refuses_policy_drift_without_memory_calls(fake_engine, snapshot_policy):
    engine, events = fake_engine
    engine.process = SimpleNamespace(poll=lambda: None)
    with pytest.raises(ValueError, match='identity'):
        engine.resume(replace(snapshot_policy, deployment_id='new-release'), deadline=1000)
    assert events == []


def test_memory_failure_closes_model_and_temp_files_without_response_text(monkeypatch, fake_engine, capsys):
    engine, events = fake_engine
    def fail(*_):
        raise RuntimeError('fixed-code-error')
    monkeypatch.setattr(engine, '_memory', fail)
    with pytest.raises(RuntimeError, match='fixed-code-error'):
        engine.prepare()
    assert events[-1] == 'stop' and engine.process is engine.directory is None
    assert 'synthetic-private-canary' not in str(capsys.readouterr())


@pytest.mark.parametrize('response', [httpx.Response(503, text='synthetic-private-canary'),
    httpx.Response(302, headers={'location': 'https://unapproved.invalid/private'})])
def test_memory_api_refuses_errors_and_redirects_without_body_echo(monkeypatch, snapshot_policy, response):
    real_client = httpx.Client
    def client(**kwargs):
        assert kwargs == {'trust_env': False, 'follow_redirects': False}
        return real_client(transport=httpx.MockTransport(lambda request: response), **kwargs)
    monkeypatch.setattr(snapshot_runtime.httpx, 'Client', client)
    engine = snapshot_runtime.SnapshotEngine(snapshot_policy, QueryPathSettings.from_env({}))
    with pytest.raises(RuntimeError, match='memory transition failed') as error:
        engine._memory('release', snapshot_runtime.time.monotonic() + 10)
    assert 'synthetic-private-canary' not in str(error.value)


def test_capture_then_post_restore_creates_transport_and_fresh_audit(monkeypatch, snapshot_policy):
    events = []
    class Engine:
        process = SimpleNamespace(pid=4321)
        def __init__(self, *args):
            pass
        def prepare(self):
            events.append('prepare')
        def resume(self, manifest, **kwargs):
            assert manifest == snapshot_policy
            events.append('resume')
        def close(self):
            events.append('engine_stop')
    monkeypatch.setattr(deployment, 'SnapshotEngine', Engine)
    monkeypatch.setattr(deployment, 'verify_model_content', lambda *a, **k: events.append('reverify'))
    monkeypatch.setattr(deployment, 'wait_for_server', lambda *a, **k: events.append('http_ready'))
    def spawn(command, **kwargs):
        assert events == ['prepare', 'resume', 'reverify']
        assert kwargs['env']['ASSISTANT_GENERATION_ENGINE_PID'] == '4321'
        assert len(kwargs['pass_fds']) == 1
        events.append('http_spawn')
        return SimpleNamespace()
    monkeypatch.setattr(deployment.subprocess, 'Popen', spawn)
    monkeypatch.setattr(deployment, 'stop_server_process', lambda *a: None)
    server = deployment.Server()
    server.prepare_snapshot()
    assert events == ['prepare'] and not hasattr(server, 'process') and not hasattr(server, 'audit_thread')
    server.start()
    assert events == ['prepare', 'resume', 'reverify', 'http_spawn', 'http_ready']
    with pytest.raises(ValueError, match='fresh container'):
        server.prepare_snapshot()  # never recapture a container that served requests
    server.stop()
    assert events[-1] == 'engine_stop'


def test_missing_prepared_engine_refuses_no_cold_fallback(monkeypatch, snapshot_policy):
    monkeypatch.setattr(deployment.subprocess, 'Popen', lambda *a, **k: pytest.fail('no second engine'))
    with pytest.raises(ValueError, match='not prepared'):
        deployment.Server().start()


@pytest.mark.parametrize('bootstrap', [False, True])
def test_default_and_bootstrap_never_capture(monkeypatch, approved_manifest, bootstrap):
    if bootstrap:
        approved_manifest.write_text(approved_manifest.read_text().replace('memory_snapshot = false', 'memory_snapshot = true')
            .replace('modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
        monkeypatch.setenv('ASSISTANT_MODAL_BOOTSTRAP', '1')
    monkeypatch.setattr(deployment, 'SnapshotEngine', lambda *a: pytest.fail('no capture'))
    server = deployment.Server()
    server.prepare_snapshot()
    assert not vars(server)
    options = deployment.server_options(QueryPathSettings.from_env({}), bootstrap=bootstrap)
    assert options['enable_memory_snapshot'] is False and 'experimental_options' not in options


def test_restore_failure_closes_engine_before_transport(monkeypatch, snapshot_policy):
    events = []
    def fail(*a, **k):
        raise RuntimeError('restore unavailable')
    server = deployment.Server()
    server.snapshot_engine = SimpleNamespace(resume=fail, close=lambda: events.append('closed'))
    monkeypatch.setattr(deployment.subprocess, 'Popen', lambda *a, **k: pytest.fail('no transport'))
    with pytest.raises(RuntimeError, match='restore unavailable'):
        server.start()
    assert events == ['closed']


def test_transport_uses_restored_engine_without_starting_model(monkeypatch, snapshot_policy):
    monkeypatch.setattr(generation_http, 'verify_model_content', lambda *a, **k: pytest.fail('parent verifies'))
    monkeypatch.setattr(generation_http.subprocess, 'Popen', lambda *a, **k: pytest.fail('no duplicate load'))
    monkeypatch.setattr(generation_http, 'stop_server_process', lambda *a: pytest.fail('parent owns engine'))
    monkeypatch.setattr(generation_http, 'wait_for_server', lambda *a, **k: None)
    process = SimpleNamespace(poll=lambda: None)
    app = generation_http.create_app(restored_process=process)
    async def scenario():
        async with app.router.lifespan_context(app):
            assert app.state.process is process and isinstance(app.state.client, httpx.AsyncClient)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                for route in ('/release_memory_occupation', '/resume_memory_occupation', '/generate', '/v1/embeddings'):
                    assert (await client.post(route, json={})).status_code == 404
    asyncio.run(scenario())


def test_snapshot_transport_refuses_unattached_engine(snapshot_policy):
    app = generation_http.create_app()
    async def scenario():
        async with app.router.lifespan_context(app):
            pytest.fail('must not start')
    with pytest.raises(ValueError, match='refusing duplicate'):
        asyncio.run(scenario())
