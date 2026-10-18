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
        (directory / 'model.safetensors').write_bytes(data)
        models[name] = {'repository': repo, 'revision': revision, 'files': {'model.safetensors': hashlib.sha256(data).hexdigest()}}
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
                if self.name == 'batch':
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
        # One pending query exhausts the bounded queue while batch is active.
        with pytest.raises(Busy):
            await scheduler.submit('interactive', 'embedding', ['overflow'])
        await asyncio.wait_for(query, timeout=.2)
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
