"""The explicit gateway backend signs exact approved bytes and keeps pin checks."""
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from scr.shared.service_auth import ServiceKey, ServicePurpose
from scr.stores.embeddings import gateway_retrieval
from scr.stores.embeddings.gateway_retrieval import GatewayRetrievalClient
from scr.stores.embeddings.local_retrieval import LocalPins, LocalRetrievalUnavailable
from test.scr.stores.embeddings.test_local_retrieval import response_for


def make_client(handler):
    key = ServiceKey('synthetic', ServicePurpose.GATEWAY, 'university.invalid', os.urandom(32))
    auth = SimpleNamespace(signing_key=lambda **_: key)
    return GatewayRetrievalClient(base_url='https://gateway.internal.invalid', approved_origin='https://gateway.internal.invalid',
        credential=os.urandom(32).hex(), pins=LocalPins('bge-reranker-v2-m3', 'a'*64, 'b'*64),
        auth_settings=auth, site='university.invalid', cloud_approval={'data_class': 'academic'},
        http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_signed_gateway_preserves_exact_body_and_model_pin_order(monkeypatch):
    signed, sent = [], []
    def signer(facts, **_kwargs):
        signed.append(facts)
        return {'signature': 'synthetic-signature'}
    monkeypatch.setattr(gateway_retrieval, 'sign_http_request', signer)
    def upstream(req):
        sent.append(req)
        return response_for(req)
    client = make_client(upstream)
    assert client.score('synthetic query', ['a', 'b']) == [0., 1.]
    assert signed[0].body == sent[0].content
    assert json.loads(signed[0].body)['cloud_approval'] == {'data_class': 'academic'}
    assert sent[0].headers['signature'] == 'synthetic-signature'
    assert sent[0].headers['x-rag-priority'] == 'interactive'
    assert 'authorization' not in sent[0].headers


def test_real_signer_includes_class_in_digest_and_gateway_purpose():
    seen = []
    def upstream(req):
        seen.append(req)
        return response_for(req)
    client = make_client(upstream)
    assert client.score('synthetic', ['doc']) == [0.]
    assert seen[0].headers['x-raven-purpose'] == 'gateway'
    assert 'content-digest' in seen[0].headers and 'signature-input' in seen[0].headers


@pytest.mark.parametrize('status', [301, 403, 429, 503])
def test_gateway_refusal_never_falls_back(status):
    seen = []
    def upstream(req):
        seen.append(req)
        return httpx.Response(status, headers={'location': 'https://other.invalid'}, text='CANARY')
    with pytest.raises(LocalRetrievalUnavailable, match='refused'):
        make_client(upstream).score('synthetic', ['doc'])
    assert len(seen) == 1
