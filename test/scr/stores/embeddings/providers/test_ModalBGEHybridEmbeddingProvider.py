from __future__ import annotations

import json

import httpx
import pytest

from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION
from scr.model_cost_ledger import LEDGER_PATH_ENV
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import (
    ModalBGEHybridEmbeddingProvider,
)
from test.scr.test_model_cost_ledger import approved_test_envelope


def _provider(payload: object) -> ModalBGEHybridEmbeddingProvider:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=payload, request=request)
        )
    )
    provider = ModalBGEHybridEmbeddingProvider(http_client=client)
    provider.gateway_url = "https://gateway.example"
    provider._gateway_request = lambda _payload: (  # type: ignore[method-assign]
        json.dumps(_payload, separators=(",", ":")).encode(), {"content-type": "application/json"}
    )
    return provider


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


def test_hybrid_provider_enforces_input_count_and_deadline_bounds() -> None:
    provider = _provider({"model": "bge-m3-hybrid-v1", "model_revision": MODEL_REVISION, "data": []})

    with pytest.raises(ValueError):
        provider.embed_texts(["x"] * 17)
    with pytest.raises(ValueError):
        provider.embed_texts(["x"], timeout_seconds=661)


def test_hybrid_provider_configuration_check_signs_locally_without_transport_call():
    provider = _provider({})
    calls = []
    provider._gateway_request = lambda payload: (calls.append(payload) or (b"{}", {"content-type": "application/json"}))  # type: ignore[method-assign]
    provider.validate_configuration()
    assert calls == [{"model": "bge-m3-hybrid-v1", "input": ["configured"]}]


def test_empty_hybrid_provenance_has_no_asserted_revision_or_http_request():
    provider = _provider({})
    calls = []
    provider._gateway_request = lambda payload: calls.append(payload)
    result = provider.embed_texts_with_provenance([])
    assert result.embeddings == () and result.model_revision is None
    assert calls == []


@pytest.mark.parametrize('operation',['_gateway_request','_hybrid_request_within_budget','validate_configuration'])
def test_retired_hybrid_gateway_dispatch_refuses_before_http(monkeypatch,operation):
    monkeypatch.setenv('MODEL_GATEWAY_URL','https://gateway.test.invalid')
    http=httpx.Client(transport=httpx.MockTransport(lambda r:pytest.fail('legacy gateway I/O forbidden')))
    provider=ModalBGEHybridEmbeddingProvider(http_client=http)
    args=() if operation=='validate_configuration' else ({'input':['TEST-CANARY']},) if operation=='_gateway_request' else (['TEST-CANARY'],)
    kwargs={'timeout_seconds':60} if operation=='_hybrid_request_within_budget' else {}
    with pytest.raises(RuntimeError,match='legacy_retrieval_gateway_retired'): getattr(provider,operation)(*args,**kwargs)
    http.close()
