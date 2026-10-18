"""Wire contracts for the signed BGE-M3 gateway client."""

from __future__ import annotations

import httpx
import pytest

from scr.model_cost_ledger import LEDGER_PATH_ENV
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
from test.scr.test_model_cost_ledger import approved_test_envelope


def _settings() -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(ServiceKey("api-gateway", ServicePurpose.GATEWAY, "raven.localhost", b"g" * 32),),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )


@pytest.fixture(autouse=True)
def _reserved_paid_call_budget(tmp_path_factory, monkeypatch) -> None:
    """Every paid dispatch below must reserve from a real ledger first.

    The cost guard fails closed, so an offline wire-contract test has to supply
    an explicitly approved allocation of its own. The ledger file is a
    throwaway under ``tmp_path``; no real spend is involved.
    """
    envelope = approved_test_envelope(
        tmp_path_factory.mktemp("paid-call-ledger"),
        limits={"answer": 0, "auxiliary": 0, "embedding": 5_000, "rerank": 2_000},
        rates={"answer": 1, "auxiliary": 1, "embedding": 1, "rerank": 1},
    )
    monkeypatch.setenv(LEDGER_PATH_ENV, str(envelope))


@pytest.mark.parametrize('operation',['_gateway_request','_embed_texts_within_budget','validate_configuration'])
def test_retired_dense_gateway_dispatch_refuses_before_http(monkeypatch,operation):
    monkeypatch.setenv('MODEL_GATEWAY_URL','https://gateway.test.invalid')
    http=httpx.Client(transport=httpx.MockTransport(lambda r:pytest.fail('legacy gateway I/O forbidden')))
    provider=ModalBGEEmbeddingProvider(http_client=http,service_auth_settings=_settings())
    args=() if operation=='validate_configuration' else ({'input':['TEST-CANARY']},) if operation=='_gateway_request' else (['TEST-CANARY'],)
    with pytest.raises(RuntimeError,match='legacy_retrieval_gateway_retired'): getattr(provider,operation)(*args)
    http.close()
