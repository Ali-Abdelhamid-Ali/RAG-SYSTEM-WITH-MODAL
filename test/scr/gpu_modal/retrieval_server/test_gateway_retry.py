"""A cloud rerank redispatch needs another native authorization checkpoint."""
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway import service_auth
from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.gateway.config import GatewaySettings


@pytest.mark.parametrize('cloud', [True, False])
def test_cloud_503_is_not_redispatched_and_local_default_keeps_retry(
    retrieval_manifest, tmp_path, monkeypatch, cloud,
):
    configuration = retrieval_manifest.require_ready()
    token = tmp_path / 'retrieval-token'
    token.write_text('synthetic-retrieval-' + 'x' * 32)
    monkeypatch.setenv('RETRIEVAL_TOKEN_FILE', str(token))
    proxy = tmp_path / 'proxy-token'
    proxy.write_text('synthetic-proxy-' + 'y' * 32)
    monkeypatch.setenv('GATEWAY_RETRIEVAL_PROXY_TOKEN_FILE', str(proxy))

    async def verified(_request):
        return 'synthetic-key'

    async def startup(_settings):
        pass

    monkeypatch.setattr(service_auth, 'verify_gateway_request', verified)
    monkeypatch.setattr(service_auth, 'verify_gateway_startup', startup)
    import raven_service_auth.service_auth as auth

    monkeypatch.setattr(auth.ServiceAuthSettings, 'from_environment',
                        lambda: SimpleNamespace(mode='signed', environment='production'))
    settings = GatewaySettings(
        api_key='',
        environment='production', service_auth_mode='signed', service_auth_site='university.invalid',
        modal_proxy_token='synthetic-generation-' + 'z' * 32,
        medmo_url='https://university--generation.modal.run',
        embedding_url='http://127.0.0.2:8080', reranker_url='http://127.0.0.3:8080',
        cold_start_retry_max_attempts=3,
    )
    body = {**configuration['reranker'], 'query': 'synthetic query', 'documents': ['synthetic passage']}
    if cloud:
        settings = replace(settings, reranker_backend='modal', reranker_url=retrieval_manifest.modal_url)
        body['cloud_approval'] = configuration['cloud']
    else:
        # No retrieval configuration: preserve the existing default path.
        monkeypatch.delenv('RETRIEVAL_TOKEN_FILE')
        monkeypatch.delenv('ASSISTANT_RETRIEVAL_MANIFEST_FILE')
        monkeypatch.delenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256')
        assert settings.reranker_backend == 'local'

    calls = []

    def upstream(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, json={'detail': 'retrieval unavailable'}, headers={'Retry-After': '1'})
        return httpx.Response(200, json={'data': [{'index': 0, 'relevance_score': 0.7}]})

    with TestClient(create_app(settings, transport=httpx.MockTransport(upstream))) as client:
        response = client.post('/v1/rerank', json=body)

    assert response.status_code == (503 if cloud else 200)
    assert len(calls) == (1 if cloud else 2)
    assert all(str(call.url) == settings.reranker_url + '/v1/rerank' for call in calls)
    assert all('cloud_approval' not in json.loads(call.content) for call in calls)
    if cloud:
        assert calls[0].headers['authorization'] == 'Bearer ' + proxy.read_text()
        assert response.json() == {'detail': 'retrieval unavailable'}
    else:
        assert all('authorization' not in call.headers for call in calls)
