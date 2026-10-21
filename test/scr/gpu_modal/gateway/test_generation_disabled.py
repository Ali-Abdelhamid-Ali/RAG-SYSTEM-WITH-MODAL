"""Temporary generation-off bring-up retains retrieval, auth and refusal evidence."""
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway import telemetry
from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.gateway.assistant_v2 import Refusal
from scr.gpu_modal.gateway.config import GatewaySettings
from scr.gpu_modal.manifest import DEFAULT_MANIFEST
from test.scr.gpu_modal.gateway.test_app import _auth_headers, _gateway_settings
from test.scr.gpu_modal.gateway.wire_helpers import MemoryPermitConsumer, inference_body


def configure(monkeypatch, mode):
    monkeypatch.setenv('ASSISTANT_MODAL_MANIFEST', str(DEFAULT_MANIFEST))
    monkeypatch.setenv('GATEWAY_GENERATION_MODE', mode)
    monkeypatch.setenv('GATEWAY_API_KEY', 'a' * 32)
    monkeypatch.setenv('LOCAL_RETRIEVAL_URL', 'https://retrieval:8443')
    monkeypatch.setenv('MODAL_PROXY_TOKEN_FILE', '/nonexistent/no-token')
    monkeypatch.delenv('MODAL_PROXY_TOKEN', raising=False)


def test_disabled_starts_without_modal_approvals_or_token_and_never_probes_modal(monkeypatch):
    configure(monkeypatch, 'disabled')
    settings = GatewaySettings.from_env()
    assert settings.generation_mode == 'disabled' and settings.modal_proxy_token == ''
    calls = []
    def upstream(request):
        calls.append(request)
        assert request.url.host == 'retrieval'
        return httpx.Response(200, json={'status': 'ok'} if request.method == 'GET' else {'data': []})
    with TestClient(create_app(settings, transport=httpx.MockTransport(upstream))) as client:
        ready = client.get('/health/ready?probe=upstream')
        assert ready.status_code == 200
        assert ready.json()['generation'] == 'disabled' and ready.json()['deployment'] is None
        for route, body in [('embeddings', {'model': 'bge-m3', 'input': ['synthetic']}),
                            ('hybrid/embeddings', {'model': 'bge-m3-hybrid-v1', 'input': ['synthetic']}),
                            ('rerank', {'model': 'bge-reranker-v2-m3', 'query': 'synthetic', 'documents': ['synthetic']})]:
            assert client.post('/v1/' + route, json=body, headers=_auth_headers()).status_code == 200
    assert len([r for r in calls if r.method == 'POST']) == 3


def test_disabled_refusal_is_typed_metered_no_dispatch_and_does_not_consume_permit(monkeypatch, caplog):
    # Build a structurally valid request, then withdraw the deployment approvals.
    body = inference_body()
    configure(monkeypatch, 'disabled')
    calls = []
    consumer = MemoryPermitConsumer()
    metric = telemetry.ADMISSION_REFUSALS.labels('none', 'interactive', 'generation_disabled')._value.get()
    settings = GatewaySettings.from_env()
    with TestClient(create_app(settings, transport=httpx.MockTransport(lambda r: calls.append(r)),
                              permit_consumer=consumer)) as client:
        assert client.post('/v1/chat/completions', json=body).status_code == 401
        response = client.post('/v1/chat/completions', json=body, headers=_auth_headers())
        assert response.status_code == 503
        refusal = Refusal.model_validate(response.json())
        assert refusal.code == 'unavailable' and refusal.retryable is False
        assert response.headers['x-rag-refusal-reason'] == 'generation_disabled'
        assert response.headers['x-rag-dispatch-state'] == 'not-dispatched'
        body['prompt'] = 'tampered-private-canary'
        assert client.post('/v1/chat/completions', json=body, headers=_auth_headers()).status_code == 403
    assert calls == [] and consumer.used == set()
    assert telemetry.ADMISSION_REFUSALS.labels('none', 'interactive', 'generation_disabled')._value.get() == metric + 1
    assert 'tampered-private-canary' not in caplog.text


def test_strict_remains_default_and_requires_modal_token_and_approvals(monkeypatch, tmp_path):
    import re

    configure(monkeypatch, 'strict')
    # Withdraw approvals in the fixture even when the operator policy is filled.
    policy = tmp_path / 'unapproved.toml'
    policy.write_text(re.sub(r'^(compute_region|routing_region)\s*=.*$', r'\1 = ""',
                             DEFAULT_MANIFEST.read_text(), flags=re.M))
    monkeypatch.setenv('ASSISTANT_MODAL_MANIFEST', str(policy))
    monkeypatch.delenv('GATEWAY_GENERATION_MODE')
    with pytest.raises(ValueError, match='TOKEN'):
        GatewaySettings.from_env()
    monkeypatch.delenv('MODAL_PROXY_TOKEN_FILE')
    monkeypatch.setenv('MODAL_PROXY_TOKEN', 'synthetic')
    with pytest.raises(ValueError, match='region'):
        GatewaySettings.from_env()
    with pytest.raises(ValueError, match='region'):
        with TestClient(create_app(_gateway_settings())):
            pass


def test_unknown_generation_mode_fails_closed(monkeypatch):
    configure(monkeypatch, 'disable')
    with pytest.raises(ValueError, match='GENERATION_MODE'):
        GatewaySettings.from_env()
    with pytest.raises(ValueError, match='GENERATION_MODE'):
        replace(_gateway_settings(), generation_mode='typo').validate_egress()


def test_disabled_relays_into_authenticated_pinned_retrieval(monkeypatch, tmp_path):
    import json

    from infrastructure.retrieval.server import create_app as retrieval_app
    from test.infrastructure.retrieval.test_server import FakeScheduler

    configure(monkeypatch, 'disabled')
    credential = tmp_path / 'retrieval-token'
    credential.write_text('synthetic-local-retrieval-token-0000')
    configuration = {'embedding': {'model': 'bge-m3', 'model_digest': 'a' * 64,
                     'tokenizer_digest': 'b' * 64, 'normalization': 'l2'},
                     'reranker': {'model': 'bge-reranker-v2-m3', 'model_digest': 'c' * 64,
                     'tokenizer_digest': 'd' * 64, 'normalization': 'none'}}
    pins = tmp_path / 'retrieval.json'
    pins.write_text(json.dumps(configuration))
    monkeypatch.setenv('RETRIEVAL_TOKEN_FILE', str(credential))
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_FILE', str(pins))
    scheduler = FakeScheduler()
    with TestClient(retrieval_app(scheduler, credential=credential.read_text(), configuration=configuration)) as local:
        def upstream(request):
            assert request.headers['authorization'] == 'Bearer ' + credential.read_text()
            response = local.post(request.url.path, content=request.content, headers=dict(request.headers))
            return httpx.Response(response.status_code, content=response.content, headers=response.headers)
        with TestClient(create_app(GatewaySettings.from_env(), transport=httpx.MockTransport(upstream))) as gateway:
            for route, body in [('embeddings', {'input': ['synthetic']}), ('hybrid/embeddings', {'input': ['synthetic']}),
                                ('rerank', {'query': 'synthetic', 'documents': ['a', 'b']})]:
                result = gateway.post('/v1/' + route, headers={**_auth_headers(), 'X-RAG-Priority': 'batch'}, json=body)
                assert result.status_code == 200
                assert result.json()['model_digest'] == configuration['reranker' if route == 'rerank' else 'embedding']['model_digest']
    assert all(call[0] == 'batch' for call in scheduler.calls)


def test_signed_disabled_refusal_and_replay_without_unused_bearer_key(monkeypatch, tmp_path):
    import base64
    import json

    from raven_service_auth import service_auth

    from scr.gpu_modal.gateway import service_auth as gateway_auth

    body = inference_body()
    configure(monkeypatch, 'disabled')
    monkeypatch.delenv('GATEWAY_API_KEY')
    monkeypatch.delenv('GATEWAY_API_KEYS', raising=False)
    monkeypatch.setenv('GATEWAY_SERVICE_AUTH_MODE', 'signed')
    monkeypatch.setenv('GATEWAY_ENVIRONMENT', 'isolated')
    monkeypatch.setenv('GATEWAY_SERVICE_AUTH_SITE', 'university.invalid')
    keyring = tmp_path / 'inbound.keyring'
    keyring.write_text(json.dumps([{'key_id': 'gateway-test', 'purpose': 'gateway', 'site': 'university.invalid',
        'secret': base64.b64encode(b's' * 32).decode(), 'status': 'active', 'not_after': None}]))
    keyring.chmod(0o600)
    for name, value in {'MODE': 'signed', 'ENVIRONMENT': 'isolated', 'AUTHORITY': 'testserver',
                        'KEYRING_FILE': str(keyring), 'REPLAY_REDIS_URL': 'redis://replay.invalid:6379/0',
                        'ALLOW_INSECURE_SAME_HOST_HTTP': 'true'}.items():
        monkeypatch.setenv('RAVEN_SERVICE_AUTH_' + name, value)
    seen = set()
    class ReplayStore:
        @classmethod
        def from_url(cls, _url):
            return cls()
        async def verify_durable_configuration(self):
            pass
        async def consume(self, *, key, ttl_seconds):
            if key in seen:
                return False
            seen.add(key)
            return True
        async def close(self):
            pass
    monkeypatch.setattr(gateway_auth.service_auth, 'RedisReplayStore', ReplayStore)
    auth = service_auth.ServiceAuthSettings.from_environment()
    raw = json.dumps(body).encode()
    headers = service_auth.sign_http_request(service_auth.ServiceAuthRequest('POST', 'http', 'testserver',
        '/v1/chat/completions', '', {}, raw), key=auth.signing_key(purpose=service_auth.ServicePurpose.GATEWAY,
        site='university.invalid'), owner_user_id=None, channel_id=None, nonce='a' * 24)
    calls, consumer = [], MemoryPermitConsumer()
    with TestClient(create_app(GatewaySettings.from_env(), transport=httpx.MockTransport(lambda r: calls.append(r)),
                              permit_consumer=consumer)) as client:
        result = client.post('/v1/chat/completions', content=raw, headers={**headers, 'x-request-id': '-correlation'})
        assert result.status_code == 503
        assert Refusal.model_validate(result.json()).request_id == body['request_id']
        assert client.post('/v1/chat/completions', content=raw, headers=headers).status_code == 401
    assert not calls and not consumer.used
