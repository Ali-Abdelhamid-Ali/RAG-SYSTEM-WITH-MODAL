"""Primary Gateway principal selection for signed retrieval-side clients."""
from __future__ import annotations

import httpx
import pytest

from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
from scr.stores.rerankers.providers.modal_bge_reranker import ModalBGEReranker


def _dual_auth() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080",
        keys=(
            ServiceKey("gateway-primary", ServicePurpose.GATEWAY, "raven.localhost", b"p" * 32),
            ServiceKey("gateway-auxiliary", ServicePurpose.GATEWAY, "raven.localhost", b"a" * 32),
        ),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )


def _signature_key_id(headers: dict[str, str]) -> str:
    value = next(value for name, value in headers.items() if name.lower() == "signature-input")
    return value.split('keyid="', 1)[1].split('"', 1)[0]


@pytest.mark.parametrize('provider',[ModalBGEEmbeddingProvider,ModalBGEHybridEmbeddingProvider,ModalBGEReranker])
def test_retired_retrieval_cannot_reuse_generation_gateway_keys(provider,monkeypatch):
    monkeypatch.setenv('MODEL_GATEWAY_URL','https://gateway.test.invalid')
    monkeypatch.setenv('RAVEN_CHAT_GATEWAY_KEY_ID','gateway-primary')
    http=httpx.Client(transport=httpx.MockTransport(lambda r:pytest.fail('no generation key reuse')))
    with pytest.raises(RuntimeError,match='legacy_retrieval_gateway_retired'):
        provider(http_client=http,service_auth_settings=_dual_auth()).validate_configuration()
    http.close()
