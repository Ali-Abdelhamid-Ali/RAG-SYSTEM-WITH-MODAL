"""Strict production mounts, real signed auth and mocked infrastructure only."""
import base64
import json
import re
import secrets
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from raven_service_auth import service_auth

from scr.gpu_modal.gateway import service_auth as gateway_auth
from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.gateway.assistant_v2 import GROUNDED_TEMPLATE_DIGEST
from scr.gpu_modal.gateway.config import GatewaySettings
from scr.gpu_modal.manifest import load_manifest
from test.scr.gpu_modal.gateway.test_general import GeneralSealer, body_for_general
from test.scr.gpu_modal.gateway.wire_helpers import MemoryPermitConsumer, SyntheticResultSealer, inference_body

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize('image_source', ['registry', 'modal_build'])
@pytest.mark.parametrize('answer_mode', ['grounded', 'general'])
@pytest.mark.parametrize('missing', [None, 'endpoint', 'proxy', 'keyring'])
def test_strict_production_mounts_boot_without_bearer_and_fail_closed(monkeypatch, tmp_path, approved_manifest, missing, image_source, answer_mode):
    # Derive an isolated mounted manifest; do not change shared fixture setup.
    mounted = tmp_path / 'production-manifest.toml'
    document = approved_manifest.read_text()
    overrides = {'template_digest': GROUNDED_TEMPLATE_DIGEST,
        'modal_url': 'https://university--university-assistant-generation-prod-server.eu-west.modal.direct'}
    if image_source == 'modal_build':
        overrides.update(image_source='modal_build', image_ref='', image_digest='', image_pull_secret='',
            dockerfile_sha256='a' * 64, requirements_sha256='b' * 64, build_context_sha256='c' * 64)
    for field, value in overrides.items():
        document = re.sub(r'^' + field + r' = .*$', field + ' = "' + value + '"', document, flags=re.M)
    mounted.write_text(document)
    monkeypatch.setenv('ASSISTANT_MODAL_MANIFEST', str(mounted))
    policy = load_manifest()
    # prepare2 writes this env file; compose consumes MEDMO_SERVER_URL from it.
    endpoint = tmp_path / 'modal-endpoint.env'
    endpoint.write_text('MEDMO_SERVER_URL=' + policy.modal_url + '\n')
    proxy = tmp_path / 'modal-proxy-token'
    proxy.write_text('MODAL_PROXY_TOKEN=' + secrets.token_urlsafe(32))
    keyring = tmp_path / 'inbound.keyring'
    keyring.write_text(json.dumps([{'key_id': 'test-gateway', 'purpose': 'gateway', 'site': 'university.invalid',
        'secret': base64.b64encode(secrets.token_bytes(32)).decode(), 'status': 'active', 'not_after': None}]))
    retrieval = tmp_path / 'retrieval-token.key'
    retrieval.write_text(secrets.token_urlsafe(32))
    pins = tmp_path / 'retrieval.json'
    pins.write_text(json.dumps({'embedding': {'model': 'bge-m3'}, 'reranker': {'model': 'bge-reranker-v2-m3'}}))
    for path in (endpoint, proxy, keyring, retrieval, pins, mounted):
        path.chmod(0o600)
    env = yaml.safe_load((ROOT / 'infrastructure/production/compose.yml').read_text())['services']['gateway']['environment']
    # Apply the actual compose authentication/egress contract, mapping mounted
    # paths into a temporary directory. No real secrets or CA files are read.
    for name, value in env.items():
        if name.startswith(('GATEWAY_', 'RAVEN_SERVICE_AUTH_')) and '${' not in str(value):
            monkeypatch.setenv(name, str(value))
    values = {'GATEWAY_GENERATION_MODE': 'strict', 'GATEWAY_SERVICE_AUTH_SITE': 'university.invalid',
        'RAVEN_SERVICE_AUTH_KEYRING_FILE': str(keyring), 'MODAL_PROXY_TOKEN_FILE': str(proxy),
        'RETRIEVAL_TOKEN_FILE': str(retrieval), 'ASSISTANT_RETRIEVAL_MANIFEST_FILE': str(pins),
        'BGE_SERVER_URL': env['BGE_SERVER_URL'], 'RERANKER_SERVER_URL': env['RERANKER_SERVER_URL'],
        'HYBRID_BGE_SERVER_URL': env['HYBRID_BGE_SERVER_URL']}
    values.update(dict(line.split('=', 1) for line in endpoint.read_text().splitlines()))
    if missing == 'endpoint':
        values['MEDMO_SERVER_URL'] = ''
    elif missing == 'proxy':
        proxy.unlink()
    elif missing == 'keyring':
        keyring.unlink()
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    for name in ('GATEWAY_API_KEY', 'GATEWAY_API_KEYS', 'MODAL_PROXY_TOKEN', 'SSL_CERT_FILE'):
        monkeypatch.delenv(name, raising=False)
    seen = set()
    class ReplayStore:
        @classmethod
        def from_url(cls, url):
            assert url == 'redis://auth-replay:6379/0'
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
    calls = []
    def upstream(request):
        calls.append(request)
        if request.url.host == 'retrieval':
            assert request.headers['authorization'] == 'Bearer ' + retrieval.read_text()
        else:
            assert request.headers['authorization'] == 'Bearer ' + proxy.read_text().split('=', 1)[1]
        return httpx.Response(200, json={'status': 'ready'} if request.method == 'GET' else
            {'choices': [{'message': {'content': 'TEST synthetic answer'}}]},
            headers={'x-request-id': 'modal-rewritten-id', 'x-university-execution-id': 'exec-test'})
    def boot():
        settings = GatewaySettings.from_env()
        assert settings.api_key == '' and settings.api_keys == ()
        return TestClient(create_app(settings, transport=httpx.MockTransport(upstream),
            permit_consumer=MemoryPermitConsumer(), result_sealer=GeneralSealer() if answer_mode == 'general' else SyntheticResultSealer()), base_url='https://gateway:8443')
    if missing:
        with pytest.raises((ValueError, RuntimeError)):
            with boot():
                pytest.fail('invalid production mounts booted')
        assert not calls
        return
    with boot() as client:
        ready = client.get('/readyz?probe=upstream')
        assert ready.status_code == 200 and ready.json()['generation'] == 'enabled'
        assert ready.json()['verified'] is True
        body = body_for_general() if answer_mode == 'general' else inference_body()
        assert client.post('/v1/chat/completions', json=body).status_code == 401
        assert client.post('/v1/chat/completions', json=body, headers={'authorization': 'Bearer unused'}).status_code == 401
        raw = json.dumps(body).encode()
        auth = service_auth.ServiceAuthSettings.from_environment()
        headers = service_auth.sign_http_request(service_auth.ServiceAuthRequest('POST', 'https', 'gateway:8443',
            '/v1/chat/completions', '', {}, raw), key=auth.signing_key(purpose=service_auth.ServicePurpose.GATEWAY,
                site='university.invalid'), owner_user_id=None, channel_id=None, nonce=secrets.token_urlsafe(24))
        response = client.post('/v1/chat/completions', content=raw, headers=headers)
        assert response.status_code == 200
        assert response.json()['provenance']['execution_id'] == 'exec-test'
        assert response.json()['provenance']['gateway_request_id'] != 'modal-rewritten-id'
        dispatch = next(r for r in calls if r.method == 'POST')
        assert json.loads(dispatch.content)['request_id'] == body['request_id']
        assert client.post('/v1/chat/completions', content=raw, headers=headers).status_code == 401
