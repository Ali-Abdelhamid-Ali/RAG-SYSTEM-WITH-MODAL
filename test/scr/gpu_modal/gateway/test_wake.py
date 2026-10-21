"""No real sockets/GPU: isolated purpose, replay/coalescing and readiness only."""
import base64
import json
import secrets
import time
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway import wake_auth
from scr.gpu_modal.gateway.app import create_app
from test.scr.gpu_modal.gateway.test_app import _gateway_settings
from test.scr.gpu_modal.gateway.wire_helpers import MemoryPermitConsumer


@pytest.fixture
def wake_client(tmp_path, monkeypatch):
    key = secrets.token_bytes(32)
    ring = {'active_key_id': 'TEST-wake', 'keys': {'TEST-wake': base64.b64encode(key).decode()}}
    path = tmp_path / 'wake.json'
    path.write_text(json.dumps(ring)); path.chmod(0o600)
    monkeypatch.setenv('GATEWAY_WAKE_KEYRING_FILE', str(path))
    settings = replace(_gateway_settings(), wake_enabled=True, service_auth_site='university.test')
    calls, seen = [], set()
    class Store:
        mode = 1
        async def reserve(self, site, nonce):
            assert site == 'university.test'
            if nonce in seen: return 0
            seen.add(nonce)
            return self.mode
    store = Store()
    consumer = MemoryPermitConsumer()
    def upstream(request):
        calls.append(request)
        assert request.method == 'GET' and request.url.path == settings.medmo_readiness_path
        assert request.content == b''
        assert not any(name.startswith('x-wake') for name in request.headers)
        return httpx.Response(upstream.status, json={'status': 'ready'})
    upstream.status = 503
    app = create_app(settings, transport=httpx.MockTransport(upstream), permit_consumer=consumer)
    with TestClient(app) as client:
        app.state.wake_store = store
        yield client, ring, calls, consumer, store, upstream


def signed(ring, **kwargs):
    return wake_auth.headers(ring, kwargs.get('site', 'university.test'),
        kwargs.get('timestamp', int(time.time())), kwargs.get('nonce', secrets.token_hex(16)))


def test_wake_503_is_warming_duplicate_is_idempotent_and_never_consumes_permit(wake_client):
    client, ring, calls, consumer, _, _ = wake_client
    headers = signed(ring)
    for _ in range(2):
        reply = client.post('/v1/wake', content=b'{}', headers=headers)
        assert reply.status_code == 202 and reply.json() == {'status': 'warming'}
    assert len(calls) == 1 and consumer.used == set()


def test_ready_then_capacity_refusal_is_closed(wake_client):
    client, ring, calls, consumer, store, upstream = wake_client
    upstream.status = 200
    assert client.post('/v1/wake', content=b'{}', headers=signed(ring)).json() == {'status': 'ready'}
    store.mode = -1
    assert client.post('/v1/wake', content=b'{}', headers=signed(ring)).status_code == 429
    assert len(calls) == 1 and consumer.used == set()


@pytest.mark.parametrize('mutation', ['missing', 'wrong_key', 'wrong_site', 'expired', 'payload', 'query', 'duplicate'])
def test_wake_authentication_precedes_upstream_and_payload_is_forbidden(wake_client, mutation):
    client, ring, calls, consumer, _, _ = wake_client
    headers = signed(ring)
    body, target = b'{}', '/v1/wake'
    if mutation == 'missing': headers = {}
    if mutation == 'wrong_key': headers['X-Wake-Signature'] = '0' * 64
    if mutation == 'wrong_site': headers = signed(ring, site='other.test')
    if mutation == 'expired': headers = signed(ring, timestamp=int(time.time()) - 61)
    if mutation == 'payload': body = b'{"prompt":"PRIVATE"}'
    if mutation == 'query': target += '?prompt=PRIVATE'
    if mutation == 'duplicate': headers = [*headers.items(), ('X-Wake-Key', 'other')]
    assert client.post(target, content=body, headers=headers).status_code in {401, 413}
    assert calls == [] and consumer.used == set()


def test_disabled_wake_does_not_contact_upstream(wake_client):
    client, ring, calls, _, _, _ = wake_client
    client.app.state.settings = replace(client.app.state.settings, wake_enabled=False)
    assert client.post('/v1/wake', content=b'{}', headers=signed(ring)).status_code == 503
    assert calls == []


def test_wake_key_cannot_authorize_generation(wake_client):
    client, ring, calls, consumer, _, _ = wake_client
    assert client.post('/v1/chat/completions', content=b'{}', headers=signed(ring)).status_code == 401
    assert calls == [] and consumer.used == set()


def test_unavailable_replay_store_does_not_probe(wake_client):
    client, ring, calls, _, _, _ = wake_client
    client.app.state.wake_store = None
    assert client.post('/v1/wake', content=b'{}', headers=signed(ring)).status_code == 503
    assert calls == []


def test_public_health_cannot_bypass_wake_authentication(wake_client):
    client, _, calls, _, _, _ = wake_client
    assert client.get('/readyz?probe=upstream').status_code == 410
    client.get('/readyz')
    assert calls == []
