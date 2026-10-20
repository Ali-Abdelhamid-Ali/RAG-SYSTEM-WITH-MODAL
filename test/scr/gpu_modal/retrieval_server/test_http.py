import asyncio
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from infrastructure.retrieval.server import create_app as local_app
from scr.gpu_modal.retrieval_server.config import wire_pins
from scr.gpu_modal.retrieval_server.http_server import create_app


class FakeEngine:
    def __init__(self):
        self.calls = []

    def infer(self, query, documents):
        self.calls.append((query, documents))
        return [{'index': i, 'relevance_score': 0.5} for i in range(len(documents))]


def body(**kwargs):
    return {**wire_pins(), 'priority': 'interactive', 'query': 'synthetic question', 'documents': ['synthetic passage'], **kwargs}


def test_response_matches_pinned_local_service(retrieval_manifest):
    engine = FakeEngine()

    class Scheduler:
        async def start(self): pass
        async def close(self): pass
        async def submit(self, _priority, _operation, values, query):
            return engine.infer(query, values)

    configuration = retrieval_manifest.require_ready()
    with TestClient(local_app(Scheduler(), configuration=configuration)) as local, TestClient(create_app(engine=engine)) as cloud:
        for priority in ('interactive', 'batch'):
            payload = body(priority=priority, documents=['first', 'second'])
            response = cloud.post('/v1/rerank', json=payload)
            expected = local.post('/v1/rerank', json=payload, headers={'x-retrieval-priority': priority})
            assert response.status_code == expected.status_code == 200
            assert response.json() == expected.json()
        assert cloud.get('/readyz').status_code == 200
        assert cloud.get('/health').status_code == 200
        assert cloud.get('/readyz').headers['cache-control'] == 'no-store'


@pytest.mark.parametrize('update', [{'model': 'bge-m3'}, {'model_digest': '0' * 64}, {'tokenizer_digest': '0' * 64},
    {'priority': 'unknown'}, {'query': ''}, {'query': 3}, {'query': 'a' * 16385}, {'documents': []}, {'documents': ['x'] * 21},
    {'documents': ['']}, {'documents': [3]}, {'documents': ['a' * 16385]}])
def test_invalid_inputs_refuse_before_inference(retrieval_manifest, update):
    engine = FakeEngine()
    with TestClient(create_app(engine=engine)) as client:
        assert client.post('/v1/rerank', json=body(**update)).status_code == 422
    assert not engine.calls


def test_invalid_json_size_and_priority_refuse_without_echo(retrieval_manifest, capsys, caplog):
    engine = FakeEngine()
    marker = 'synthetic-sensitive-marker'
    with TestClient(create_app(engine=engine)) as client:
        for content in (b'{', b'[]', b'null', b'\xff', marker.encode()):
            response = client.post('/v1/rerank', content=content)
            assert response.status_code == 422
            assert marker not in response.text
        assert client.post('/v1/rerank', json=body(), headers={'x-retrieval-priority': 'batch'}).status_code == 422
        assert client.post('/v1/rerank', content=b'x' * 262145).status_code == 413
    assert not engine.calls
    assert marker not in str(capsys.readouterr()) + caplog.text


@pytest.mark.parametrize('path', ['/v1/embeddings', '/v1/hybrid/embeddings', '/v1/chat/completions', '/docs', '/openapi.json'])
def test_legacy_and_unapproved_routes_absent(retrieval_manifest, path):
    with TestClient(create_app(engine=FakeEngine())) as client:
        assert client.post(path, json=body()).status_code == 404


@pytest.mark.parametrize('rows', [[{'index': 1, 'relevance_score': 0.5}], [{'index': True, 'relevance_score': 0.5}],
    [{'index': 0, 'relevance_score': float('nan')}], [{'index': 0, 'relevance_score': 1.1}], [], None])
def test_model_contract_failure_is_sanitized(retrieval_manifest, rows, capsys, caplog):
    engine = FakeEngine()
    engine.infer = lambda *_: rows
    with TestClient(create_app(engine=engine)) as client:
        response = client.post('/v1/rerank', json=body())
        assert response.status_code == 503
        assert response.json() == {'detail': 'retrieval unavailable'}
    assert 'synthetic question' not in str(capsys.readouterr()) + caplog.text


def test_model_exception_does_not_leak_text(retrieval_manifest, capsys, caplog):
    engine = FakeEngine()

    def fail(*_):
        raise RuntimeError('synthetic-sensitive-marker')

    engine.infer = fail
    with TestClient(create_app(engine=engine)) as client:
        response = client.post('/v1/rerank', json=body())
        assert response.status_code == 503
    assert 'synthetic-sensitive-marker' not in response.text + str(capsys.readouterr()) + caplog.text


def test_cancelled_caller_does_not_release_gpu_admission(retrieval_manifest):
    asyncio.run(cancelled_caller(retrieval_manifest))


async def cancelled_caller(retrieval_manifest):
    started, release = threading.Event(), threading.Event()
    engine = FakeEngine()
    original = engine.infer

    def blocked(query, documents):
        started.set()
        assert release.wait(5)
        return original(query, documents)

    engine.infer = blocked
    app = create_app(engine=engine)
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        first = asyncio.create_task(client.post('/v1/rerank', json=body()))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            response = await client.post('/v1/rerank', json=body())
            assert response.status_code == 429
            assert not engine.calls
        finally:
            release.set()
    assert len(engine.calls) == 1
