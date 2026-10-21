"""Cloud retrieval uses approved class/region/identity checks, never public fallback."""
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway import service_auth
from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.gateway.retrieval_policy import cloud_configuration, validate_cloud_request
from scr.gpu_modal.manifest import load_manifest
from test.scr.gpu_modal.gateway.test_app import _gateway_settings


@pytest.fixture
def retrieval_cloud(tmp_path, monkeypatch):
    policy = load_manifest()
    cloud = dict(workspace_id=policy.workspace, compute_region=policy.compute_region, routing_region=policy.routing_region,
                 approval_version=policy.approval_version, policy_digest=policy.policy_digest, data_class='academic',
                 deployment_id='retrieval-release-1', image_digest='d'*64,
                 reranker_url='https://university--rerank.modal.run', embedding_url='https://university--embedding.modal.run')
    config = {'cloud': cloud, 'reranker': {'model': 'bge-reranker-v2-m3', 'model_digest': 'e'*64, 'tokenizer_digest': 'f'*64},
              'embedding': {'model': 'bge-m3', 'model_digest': 'b'*64, 'tokenizer_digest': 'c'*64, 'normalization': 'l2'}}
    path = tmp_path / 'retrieval.json'
    path.write_text(json.dumps(config))
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_FILE', str(path))
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256', hashlib.sha256(path.read_bytes()).hexdigest())
    return config, path


def request():
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(service_auth_mode='signed'))))


@pytest.mark.parametrize('role', ['embedding', 'reranker'])
def test_approved_cloud_request_strips_internal_approval_and_keeps_pins(retrieval_cloud, role):
    config, _ = retrieval_cloud
    body = {**config[role], 'cloud_approval': config['cloud'], 'input': ['synthetic']}
    assert validate_cloud_request(request(), body, role) == {key: value for key, value in body.items() if key != 'cloud_approval'}


@pytest.mark.parametrize('field,value', [('data_class', 'unknown'), ('workspace_id', 'other'), ('compute_region', 'us-east'),
    ('routing_region', 'us-east'), ('approval_version', 'other'), ('policy_digest', '0'*64), ('image_digest', 'unpinned'),
    ('reranker_url', 'https://attacker.invalid')])
def test_modified_pinned_cloud_configuration_is_still_refused(retrieval_cloud, monkeypatch, field, value):
    config, path = retrieval_cloud
    config['cloud'][field] = value
    path.write_text(json.dumps(config))
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256', hashlib.sha256(path.read_bytes()).hexdigest())
    with pytest.raises(ValueError): cloud_configuration()


def test_missing_manifest_pin_and_unapproved_request_class_refused(retrieval_cloud, monkeypatch):
    config, _ = retrieval_cloud
    body = {**config['reranker'], 'cloud_approval': {**config['cloud'], 'data_class': 'unknown'}}
    with pytest.raises(HTTPException) as error: validate_cloud_request(request(), body, 'reranker')
    assert error.value.status_code == 403
    monkeypatch.delenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256')
    with pytest.raises(ValueError): cloud_configuration()


def test_remote_rerank_requires_signed_class_before_any_outbound_and_uses_separate_token(retrieval_cloud, tmp_path, monkeypatch):
    config, _ = retrieval_cloud
    retrieval_token = tmp_path / 'local-token'
    retrieval_token.write_text('synthetic-local-' + 'x'*32)
    proxy_token = tmp_path / 'proxy-token'
    proxy_token.write_text('synthetic-retrieval-proxy-' + 'x'*32)
    monkeypatch.setenv('RETRIEVAL_TOKEN_FILE', str(retrieval_token))
    monkeypatch.setenv('GATEWAY_RETRIEVAL_PROXY_TOKEN_FILE', str(proxy_token))
    # Authentication adapter only: class/egress/manifest checks remain real.
    async def verified(_request): return 'synthetic-gateway-key'
    async def startup(_settings): pass
    monkeypatch.setattr(service_auth, 'verify_gateway_request', verified)
    monkeypatch.setattr(service_auth, 'verify_gateway_startup', startup)
    import raven_service_auth.service_auth as auth
    monkeypatch.setattr(auth.ServiceAuthSettings, 'from_environment', lambda: SimpleNamespace(mode='signed', environment='production'))
    settings = replace(_gateway_settings(), environment='production', service_auth_mode='signed', service_auth_site='university.invalid',
        reranker_backend='modal', reranker_url=config['cloud']['reranker_url'])
    calls = []
    def upstream(req):
        calls.append(req)
        return httpx.Response(200, json={'data': [{'index': 0, 'relevance_score': .7}]})
    body = {**config['reranker'], 'query': 'synthetic', 'documents': ['synthetic']}
    with TestClient(create_app(settings, transport=httpx.MockTransport(upstream))) as client:
        assert client.post('/v1/rerank', json=body).status_code == 403
        assert calls == []
        denied = {**body, 'cloud_approval': {**config['cloud'], 'data_class': 'unknown'}}
        assert client.post('/v1/rerank', json=denied).status_code == 403
        assert calls == []
        response = client.post('/v1/rerank', json={**body, 'cloud_approval': config['cloud']})
        assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0].headers['authorization'] == 'Bearer ' + proxy_token.read_text()
    assert 'cloud_approval' not in json.loads(calls[0].content)
    assert str(calls[0].url) == config['cloud']['reranker_url'] + '/v1/rerank'


def test_local_default_still_refuses_a_public_retrieval_url():
    with pytest.raises(ValueError, match='local retrieval'):
        replace(_gateway_settings(), reranker_url='https://university--rerank.modal.run').validate_egress()


@pytest.mark.parametrize('role', ['embedding', 'reranker'])
@pytest.mark.parametrize('origin,accepted', [
    ('https://university--retrieval-server.eu-west.modal.direct', True),
    ('https://other--retrieval-server.eu-west.modal.direct', False),
    ('https://university--retrieval-server.us-east.modal.direct', False),
    ('https://university--retrieval-server.eu-west.modal.direct:443', False),
    ('https://university--retrieval-server.eu-west.modal.direct/', False),
    ('https://university--a.b.modal.run', False),
])
def test_retrieval_origins_share_modal_workspace_and_region_rule(retrieval_cloud, monkeypatch, role, origin, accepted):
    configuration, path = retrieval_cloud
    configuration['cloud'][role + '_url'] = origin
    path.write_text(json.dumps(configuration))
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256', hashlib.sha256(path.read_bytes()).hexdigest())
    settings = replace(_gateway_settings(), service_auth_mode='signed',
                       **{role + '_backend': 'modal', ('reranker_url' if role == 'reranker' else 'embedding_url'): origin})
    if accepted:
        assert cloud_configuration() == configuration
        settings.validate_egress()
    else:
        with pytest.raises(ValueError):
            cloud_configuration()
        with pytest.raises(ValueError):
            settings.validate_egress()
