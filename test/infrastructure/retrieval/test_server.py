"""Same gateway wire contracts, admission priority and artifact tamper refusal."""
import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from infrastructure.retrieval.benchmark import percentile
from infrastructure.retrieval.models import PINS, verify_models
from infrastructure.retrieval.scheduler import Busy, Scheduler
from infrastructure.retrieval.server import create_app


class FakeScheduler:
    def __init__(self):
        self.calls = []
        self.error = None
    async def start(self):
        pass
    async def close(self):
        pass
    async def submit(self, priority, operation, texts, query=''):
        self.calls.append((priority, operation, len(texts), query))
        if self.error:
            raise self.error
        if operation == 'rerank':
            return [{'index': i, 'relevance_score': .5} for i, _ in enumerate(texts)]
        return [{'object': 'embedding', 'index': i, 'embedding': [1.] + [0.] * 1023, 'sparse_embedding': {'indices': [5], 'values': [.3]}} for i, _ in enumerate(texts)]


@pytest.mark.parametrize('route,model,extra', [('embeddings', 'bge-m3', {'input': 'نص اصطناعي'}), ('hybrid/embeddings', 'bge-m3-hybrid', {'input': ['نص', 'آخر']}), ('rerank', 'bge-reranker-v2-m3', {'query': 'سؤال', 'documents': ['أ', 'ب']})])
def test_gateway_contracts(route, model, extra):
    scheduler = FakeScheduler()
    with TestClient(create_app(scheduler)) as client:
        assert client.get('/health').status_code == client.get('/readyz').status_code == 200
        response = client.post('/v1/' + route, json={'model': model, **extra})
        assert response.status_code == 200
        value = response.json()
        assert value['object'] == 'list' and value['model'] == model
        assert [row['index'] for row in value['data']] == list(range(len(value['data'])))
        if route == 'rerank':
            assert value['data'] == [{'index': 0, 'relevance_score': .5}, {'index': 1, 'relevance_score': .5}]
        else:
            assert len(value['data'][0]['embedding']) == 1024
            assert ('sparse_embedding' in value['data'][0]) == (route == 'hybrid/embeddings')
        if route != 'embeddings':
            assert len(value['model_revision']) == 40
        assert scheduler.calls[0][0] == 'interactive'


def test_batch_items_split_preserve_indices_and_explicit_priority():
    scheduler = FakeScheduler()
    with TestClient(create_app(scheduler)) as client:
        result = client.post('/v1/hybrid/embeddings', headers={'x-retrieval-priority': 'batch'}, json={'model': 'bge-m3-hybrid', 'input': ['a', 'b', 'c']})
    assert result.status_code == 200
    assert [r['index'] for r in result.json()['data']] == [0, 1, 2]
    assert [c[:3] for c in scheduler.calls] == [('batch', 'embedding', 1)] * 3


@pytest.mark.parametrize('payload', [{}, {'model': 'wrong', 'input': 'a'}, {'model': 'bge-m3', 'input': []}, {'model': 'bge-m3', 'input': ['x'] * 33}, {'model': 'bge-m3', 'input': [2]}, {'model': 'bge-m3', 'input': 'x' * 16385}, {'model': 'bge-m3', 'input': ' '}, []])
def test_invalid_contracts_refused_without_model_work(payload):
    scheduler = FakeScheduler()
    with TestClient(create_app(scheduler)) as client:
        assert client.post('/v1/embeddings', json=payload).status_code == 422
        assert not scheduler.calls


def test_body_bound_no_chat_and_error_canary_never_echoed(caplog, capsys):
    scheduler = FakeScheduler()
    with TestClient(create_app(scheduler)) as client:
        assert client.post('/v1/embeddings', content=b'x' * (256 * 1024 + 1)).status_code == 413
        assert client.post('/v1/chat/completions', json={}).status_code == 404
        scheduler.error = ValueError('sensitive-canary')
        result = client.post('/v1/embeddings', json={'model': 'bge-m3', 'input': 'sensitive-canary'})
        assert result.status_code == 503
        assert 'sensitive-canary' not in result.text + caplog.text + capsys.readouterr().out
        scheduler.error = Busy()
        assert client.post('/v1/embeddings', json={'model': 'bge-m3', 'input': 'x'}).status_code == 429


def manifest(tmp_path):
    models = {}
    for name, (repo, revision) in PINS.items():
        directory = tmp_path / name
        directory.mkdir()
        data = b'offline-fixture'
        filenames = ['model.safetensors', 'config.json', 'tokenizer.json', 'tokenizer_config.json', 'special_tokens_map.json']
        if name == 'bge-m3':
            filenames += ['sparse_linear.safetensors', 'colbert_linear.safetensors']
        for filename in filenames:
            (directory / filename).write_bytes(data)
        models[name] = {'repository': repo, 'revision': revision, 'files': {filename: hashlib.sha256(data).hexdigest() for filename in filenames}}
    raw = json.dumps({'format': 'rag-retrieval-models/1', 'models': models}).encode()
    (tmp_path / 'manifest.json').write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize('damage', ['none', 'manifest', 'weights', 'extra', 'symlink', 'revision', 'pickle'])
def test_verified_offline_model_inventory(tmp_path, damage):
    digest = manifest(tmp_path)
    if damage == 'manifest':
        digest = '0' * 64
    elif damage == 'weights':
        (tmp_path / 'bge-m3/model.safetensors').write_bytes(b'tamper')
    elif damage in {'extra', 'pickle'}:
        (tmp_path / 'bge-m3' / ('weights.bin' if damage == 'pickle' else 'unreviewed.json')).write_text('unexpected')
    elif damage == 'symlink':
        target = tmp_path / 'bge-m3/model.safetensors'
        target.unlink()
        target.symlink_to(tmp_path / 'bge-reranker-v2-m3/model.safetensors')
    elif damage == 'revision':
        path = tmp_path / 'manifest.json'
        value = json.loads(path.read_text())
        value['models']['bge-m3']['revision'] = '0' * 40
        path.write_text(json.dumps(value))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if damage == 'none':
        verify_models(tmp_path, digest)
    else:
        with pytest.raises(ValueError):
            verify_models(tmp_path, digest)


def test_priority_queue_bounds_and_batch_suspension():
    async def scenario():
        events = []
        gate = asyncio.Event()
        class Lane:
            def __init__(self, name):
                self.name = name
            async def infer(self, operation, texts, query):
                events.append(self.name + '-start')
                await gate.wait()
                return [{'index': 0}]
            def pause(self):
                events.append(self.name + '-paused')
            def resume(self):
                events.append(self.name + '-resumed')
            def close(self):
                pass
        scheduler = Scheduler(Lane('interactive'), Lane('batch'), limit=1, quantum=.05)
        await scheduler.start()
        batch = asyncio.create_task(scheduler.submit('batch', 'embedding', ['batch']))
        await asyncio.sleep(.01)
        query = asyncio.create_task(scheduler.submit('interactive', 'embedding', ['query']))
        await asyncio.sleep(.01)
        # One active interactive call plus one waiting call fills the queue.
        pending = asyncio.create_task(scheduler.submit('interactive', 'embedding', ['pending']))
        await asyncio.sleep(.01)
        with pytest.raises(Busy):
            await scheduler.submit('interactive', 'embedding', ['overflow'])
        gate.set()
        await asyncio.wait_for(query, timeout=.2)
        await pending
        assert events.index('batch-paused', events.index('batch-start')) < events.index('interactive-start')
        gate.set()
        await batch
        await scheduler.close()
        with pytest.raises(Busy):
            await scheduler.submit('interactive', 'embedding', ['closed'])
    asyncio.run(scenario())
    with pytest.raises(ValueError):
        Scheduler(None, None, quantum=.101)


def test_benchmark_thresholds_and_docker_offline_contract():
    assert percentile([1, 2, 3, 4, 5]) == 5
    root = Path(__file__).resolve().parents[3]
    docker = (root / 'infrastructure/retrieval/Dockerfile').read_text()
    assert '--no-index' in docker and '--require-hashes' in docker
    assert 'USER 10001:10001' in docker and 'ARG PYTHON_BASE' in docker


def test_model_failure_readiness_and_invalid_priority_fail_closed():
    scheduler = FakeScheduler()
    with TestClient(create_app(scheduler)) as client:
        assert client.post('/v1/embeddings', headers={'x-retrieval-priority': 'untrusted'}, json={'model': 'bge-m3', 'input': 'x'}).status_code == 422
        assert not scheduler.calls
        scheduler.healthy = False
        assert client.get('/readyz').status_code == 503
        assert client.post('/v1/embeddings', json={'model': 'bge-m3', 'input': 'x'}).status_code == 503
        assert not scheduler.calls


def test_paused_large_batch_response_cannot_block_interactive_event_loop():
    import multiprocessing as mp  # noqa: PLC0415 - isolated IPC regression

    from infrastructure.retrieval.scheduler import ProcessLane  # noqa: PLC0415

    async def scenario():
        context = mp.get_context('fork')
        parent, child = context.Pipe()
        def send_large_frame():
            parent.close()
            child.send(('ok', b'x' * (1024 * 1024)))
            child.close()
        lane = ProcessLane.__new__(ProcessLane)
        lane.pipe = parent
        lane.process = context.Process(target=send_large_frame)
        lane.paused = False
        lane.process.start()
        child.close()
        try:
            while not parent.poll():
                await asyncio.sleep(.001)
            lane.pause()
            receiving = asyncio.create_task(lane.receive(timeout=2))
            # A synchronous pipe.recv here deadlocks the event loop while the
            # batch child is paused partway through its large pipe frame.
            await asyncio.sleep(.02)
            lane.resume()
            assert len(await asyncio.wait_for(receiving, timeout=2)) == 1024 * 1024
        finally:
            lane.close()
    asyncio.run(scenario())


def test_wp4_client_and_wp6_server_agree_on_auth_pins_priority_and_vectors():
    import httpx

    from scr.stores.embeddings.local_retrieval import LocalPins, LocalRetrievalClient
    credential = 'synthetic-offline-retrieval-credential'
    pins = LocalPins(model='bge-m3', model_digest='a' * 64, tokenizer_digest='b' * 64)
    configuration = {'embedding': vars(pins)}
    scheduler = FakeScheduler()
    with TestClient(create_app(scheduler, credential=credential, configuration=configuration)) as server:
        def handle(request):
            response = server.post(request.url.path, content=request.content, headers=dict(request.headers))
            return httpx.Response(response.status_code, content=response.content)
        with httpx.Client(transport=httpx.MockTransport(handle)) as transport:
            client = LocalRetrievalClient(base_url='https://retrieval', approved_origin='https://retrieval',
                credential=credential, pins=pins, http_client=transport)
            assert client.embed_texts(['synthetic text'])[0][0] == 1.0
            hybrid = client.embed_texts(['synthetic text'], hybrid=True, priority='batch')[0]
            assert hybrid.sparse_indices == (5,)
            assert scheduler.calls[-1][0] == 'batch'
        calls = len(scheduler.calls)
        assert server.post('/v1/embeddings', json={}).status_code == 401
        assert len(scheduler.calls) == calls


def test_real_gateway_relays_all_three_json_contracts_without_reshaping(tmp_path, monkeypatch):
    """Drive the actual gateway over an offline transport into retrieval ASGI."""
    import re

    import httpx

    from scr.gpu_modal.gateway.app import create_app as gateway_app
    from scr.gpu_modal.gateway.config import GatewaySettings

    # Supply the same explicit synthetic approval used by scoped gateway tests.
    text = Path('infrastructure/modal/manifest.toml').read_text().replace('image_source = "modal_build"', 'image_source = "registry"')
    for field in ('dockerfile_sha256', 'requirements_sha256', 'build_context_sha256'):
        text = re.sub(r'^' + field + r'\s*=.*$', field + ' = ""', text, flags=re.M)
    values = {'compute_region': 'eu-west', 'routing_region': 'eu-west', 'workspace': 'university',
              'modal_url': 'https://university--generation.modal.run', 'approved_data_classes': '["academic"]',
              'approval_version': 'approval-1', 'deployment_id': 'release-1', 'policy_version': 'policy-1',
              'policy_digest': 'a' * 64, 'image_digest': 'b' * 64, 'template_digest': 'c' * 64,
              'image_ref': 'registry.invalid/university/generation@sha256:' + 'b' * 64,
              'image_pull_secret': 'synthetic-pull-secret'}
    for field, value in values.items():
        replacement = f'{field} = {value}' if field == 'approved_data_classes' else f'{field} = "{value}"'
        text, count = re.subn(r'^' + re.escape(field) + r'\s*=.*$', replacement, text, flags=re.M)
        assert count == 1, field
    target = tmp_path / 'manifest.toml'
    target.write_text(text)
    monkeypatch.setenv('ASSISTANT_MODAL_MANIFEST', str(target))
    monkeypatch.delenv('ASSISTANT_MODAL_PROFILE', raising=False)
    key = 'synthetic-gateway-credential-00000'
    settings = GatewaySettings(api_key=key, api_keys=(key,), modal_proxy_token='synthetic-proxy-token',
                               medmo_url='https://university--generation.modal.run',
                               embedding_url='http://127.0.0.2:8080', reranker_url='http://127.0.0.3:8080',
                               hybrid_embedding_url='http://127.0.0.4:8080')
    scheduler = FakeScheduler()
    expected = []
    with TestClient(create_app(scheduler)) as retrieval:
        def relay(request):
            result = retrieval.post(request.url.path, content=request.content, headers=dict(request.headers))
            expected.append(result.json())
            return httpx.Response(result.status_code, content=result.content, headers={'content-type': 'application/json'})

        transport = httpx.MockTransport(relay)
        with TestClient(gateway_app(settings, transport=transport)) as gateway:
            for route, body in [
                ('embeddings', {'model': 'bge-m3', 'input': ['synthetic']}),
                ('hybrid/embeddings', {'model': 'bge-m3-hybrid-v1', 'input': ['synthetic']}),
                ('rerank', {'model': 'bge-reranker-v2-m3', 'query': 'synthetic', 'documents': ['a', 'b']}),
            ]:
                result = gateway.post('/v1/' + route, headers={'authorization': 'Bearer ' + key}, json=body)
                assert result.status_code == 200
                assert result.json() == expected[-1]
                assert result.json()['object'] == 'list'
                rows = result.json()['data']
                assert [r['index'] for r in rows] == list(range(len(rows)))
                if route == 'rerank':
                    assert all(set(row) == {'index', 'relevance_score'} for row in rows)
                else:
                    assert len(rows[0]['embedding']) == 1024
                    assert ('sparse_embedding' in rows[0]) == (route == 'hybrid/embeddings')
    assert [call[1] for call in scheduler.calls] == ['embedding', 'embedding', 'rerank']


def test_configured_hybrid_accepts_gateway_model_with_all_local_pins():
    scheduler = FakeScheduler()
    pin = {'model': 'bge-m3', 'model_digest': 'a' * 64, 'tokenizer_digest': 'b' * 64, 'normalization': 'l2'}
    with TestClient(create_app(scheduler, configuration={'embedding': pin})) as client:
        response = client.post('/v1/hybrid/embeddings', headers={'x-retrieval-priority': 'interactive'},
                               json={**pin, 'model': 'bge-m3-hybrid-v1', 'priority': 'interactive', 'input': ['synthetic']})
    assert response.status_code == 200
    assert response.json()['model'] == 'bge-m3-hybrid-v1'
    assert response.json()['model_digest'] == pin['model_digest']


def test_runtime_versions_pinned_offline_and_reviewed_metadata_in_image():
    requirements = Path('infrastructure/retrieval/requirements-input.txt').read_text()
    docker = Path('infrastructure/retrieval/Dockerfile').read_text()
    for pin in ('torch==2.14.1+cpu', 'transformers==4.57.6', 'safetensors==0.8.0'):
        assert pin in requirements
    assert '-c /build/requirements-input.txt' in docker
    assert 'COPY infrastructure/retrieval/MODEL_PINS.json' in docker
    assert 'HF_HUB_OFFLINE=1' in docker and 'TRANSFORMERS_OFFLINE=1' in docker


def test_readiness_fingerprints_the_loaded_configuration_bytes(monkeypatch, tmp_path):
    from infrastructure.retrieval import server
    artifacts = {'models': {name: {'files': {'tokenizer.json': 'a' * 64}} for name in ('bge-m3', 'bge-reranker-v2-m3')}}
    configuration = {}
    for role, model in [('embedding', 'bge-m3'), ('reranker', 'bge-reranker-v2-m3')]:
        files = artifacts['models'][model]['files']
        configuration[role] = {'model': model, 'model_digest': hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
                               'tokenizer_digest': files['tokenizer.json']}
    raw = json.dumps(configuration, indent=3).encode() + b'\n'
    manifest_file = tmp_path / 'manifest.json'
    manifest_file.write_bytes(raw)
    credential = tmp_path / 'credential'
    credential.write_text('a' * 40)
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_FILE', str(manifest_file))
    monkeypatch.setenv('RETRIEVAL_TOKEN_FILE', str(credential))
    monkeypatch.setenv('RETRIEVAL_MODELS_ROOT', str(tmp_path))
    monkeypatch.setenv('RETRIEVAL_MANIFEST_SHA256', 'b' * 64)
    monkeypatch.setattr(server, 'verify_models', lambda *_args: artifacts)
    class Lane:
        def __init__(self, *_args):
            pass
        async def receive(self, **_kwargs):
            pass
        def close(self):
            pass
    monkeypatch.setattr(server, 'ProcessLane', Lane)
    monkeypatch.setattr(server, 'Scheduler', lambda *_args, **_kwargs: FakeScheduler())
    app = server.create_app()
    with TestClient(app) as client:
        response = client.get('/health/ready')
        assert response.status_code == 200
        assert response.json()['manifest_sha256'] == hashlib.sha256(raw).hexdigest()
        assert response.json() == client.get('/readyz').json()
        assert response.headers['cache-control'] == 'no-store'
        manifest_file.write_bytes(b'replaced-after-loading')
        assert client.get('/readyz').json()['manifest_sha256'] == hashlib.sha256(raw).hexdigest()
    assert app.state.ready is False


def test_cpu_startup_defaults_to_one_shared_model_worker_and_all_assigned_cores(tmp_path, monkeypatch):
    from infrastructure.retrieval import server

    digest = manifest(tmp_path)
    artifacts = json.loads((tmp_path / 'manifest.json').read_bytes())
    configuration = {}
    for role, name in [('embedding', 'bge-m3'), ('reranker', 'bge-reranker-v2-m3')]:
        files = artifacts['models'][name]['files']
        configuration[role] = {'model': name, 'model_digest': hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
                               'tokenizer_digest': files['tokenizer.json']}
    config_path = tmp_path / 'configuration.json'
    config_path.write_text(json.dumps(configuration))
    token_path = tmp_path / 'token'
    token_path.write_text('synthetic-token-' + 'x'*32)
    values = {'RETRIEVAL_DEVICE': 'cpu', 'RETRIEVAL_TOKEN_FILE': str(token_path), 'ASSISTANT_RETRIEVAL_MANIFEST_FILE': str(config_path),
              'RETRIEVAL_MODELS_ROOT': str(tmp_path), 'RETRIEVAL_MANIFEST_SHA256': digest, 'OMP_NUM_THREADS': '2'}
    for name, value in values.items(): monkeypatch.setenv(name, value)
    monkeypatch.delenv('RETRIEVAL_SINGLE_PROCESS', raising=False)
    monkeypatch.delenv('RETRIEVAL_INTERACTIVE_CONCURRENCY', raising=False)
    monkeypatch.setattr(server, 'cpu_cores', lambda: 6)
    monkeypatch.setattr(server, 'verify_models', lambda *_args: artifacts)
    lanes = []
    class Lane:
        def __init__(self, *_args): lanes.append(self)
        async def receive(self, **_kwargs): return None
        def close(self): pass
        def pause(self): pytest.fail('shared worker paused')
    monkeypatch.setattr(server, 'ProcessLane', Lane)
    with TestClient(create_app()) as client:
        assert client.get('/readyz').status_code == 200
        assert len(lanes) == 1
        assert server.os.environ['OMP_NUM_THREADS'] == '6'
