from __future__ import annotations

import json

import httpx
import pytest

from scr.model_cost_ledger import LEDGER_PATH_ENV
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import (
    HYBRID_DIMENSION,
    HybridEmbeddingResponseError,
    ModalBGEHybridEmbeddingProvider,
)
from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION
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


def test_hybrid_provider_preserves_dense_and_sparse_vectors() -> None:
    provider = _provider({
        "model": "bge-m3-hybrid-v1", "model_revision": MODEL_REVISION,
        "data": [
            {"index": 0, "embedding": [0.25] * HYBRID_DIMENSION, "sparse_embedding": {"indices": [3, 9], "values": [0.5, 1.0]}},
            {"index": 1, "embedding": [0.5] * HYBRID_DIMENSION},
        ]
    })

    result = provider.embed_texts(["first", "second"])

    assert [len(item.dense) for item in result] == [HYBRID_DIMENSION, HYBRID_DIMENSION]
    assert result[0].sparse_indices == (3, 9)
    assert result[0].sparse_values == (0.5, 1.0)
    # ``has_sparse_vector`` (no caller) was removed on 2026-10-11.
    assert result[1].sparse_indices == ()


@pytest.mark.parametrize("sparse", [
    {"indices": [2, 2], "values": [1.0, 2.0]},
    {"indices": [3], "values": [-1.0]},
    {"indices": [True], "values": [1.0]},
])
def test_hybrid_provider_rejects_invalid_sparse_contract(sparse: dict[str, object]) -> None:
    provider = _provider({"model": "bge-m3-hybrid-v1", "model_revision": MODEL_REVISION, "data": [{"index": 0, "embedding": [0.25] * HYBRID_DIMENSION, "sparse_embedding": sparse}]})

    with pytest.raises(HybridEmbeddingResponseError):
        provider.embed_texts(["first"])


@pytest.mark.parametrize("index", [True, False])
def test_hybrid_provider_rejects_boolean_response_indexes(index: bool) -> None:
    provider = _provider({"model": "bge-m3-hybrid-v1", "model_revision": MODEL_REVISION, "data": [{"index": index, "embedding": [0.25] * HYBRID_DIMENSION}]})

    with pytest.raises(HybridEmbeddingResponseError):
        provider.embed_texts(["first"])


def test_hybrid_provider_rejects_wrong_response_model_provenance() -> None:
    provider = _provider({"model": "wrong", "model_revision": MODEL_REVISION, "data": []})

    with pytest.raises(HybridEmbeddingResponseError):
        provider.embed_texts(["first"])


def test_hybrid_provider_enforces_input_count_and_deadline_bounds() -> None:
    provider = _provider({"model": "bge-m3-hybrid-v1", "model_revision": MODEL_REVISION, "data": []})

    with pytest.raises(ValueError):
        provider.embed_texts(["x"] * 17)
    with pytest.raises(ValueError):
        provider.embed_texts(["x"], timeout_seconds=661)


def test_hybrid_provider_allows_bounded_ingest_cold_start_timeout():
    provider = _provider({
        "model": "bge-m3-hybrid-v1", "model_revision": MODEL_REVISION,
        "data": [{"index": 0, "embedding": [0.25] * HYBRID_DIMENSION}],
    })
    assert len(provider.embed_texts(["x"], timeout_seconds=660)) == 1


def test_hybrid_provider_configuration_check_signs_locally_without_transport_call():
    provider = _provider({})
    calls = []
    provider._gateway_request = lambda payload: (calls.append(payload) or (b"{}", {"content-type": "application/json"}))  # type: ignore[method-assign]
    provider.validate_configuration()
    assert calls == [{"model": "bge-m3-hybrid-v1", "input": ["configured"]}]


@pytest.mark.parametrize("failure", ["timeout", "503"])
def test_hybrid_provider_transport_failure_never_retries_or_fabricates_vectors(failure):
    from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import HybridEmbeddingUnavailable
    calls = []
    responses = []
    def handler(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private diagnostic content", request=request)
        response = httpx.Response(503, text="private diagnostic content")
        responses.append(response)
        return response
    provider = _provider({})
    provider._http.close()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider._http = client
        with pytest.raises(HybridEmbeddingUnavailable) as rejected:
            provider.embed_texts(["question"])
    assert len(calls) == 1
    assert "private diagnostic content" not in str(rejected.value)
    assert all(response.is_closed for response in responses)


def test_hybrid_request_local_provenance_uses_one_response_and_is_immutable():
    from dataclasses import FrozenInstanceError
    calls = []
    responses = []
    def handler(request):
        calls.append(request)
        response = httpx.Response(200, json={
            "model": "bge-m3-hybrid-v1", "model_revision": MODEL_REVISION,
            "data": [{"index": 0, "embedding": [len(calls) / 10] * HYBRID_DIMENSION}],
        })
        responses.append(response)
        return response
    provider = _provider({})
    provider._http.close()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider._http = client
        first = provider.embed_texts_with_provenance(["first"])
        assert len(calls) == 1
        assert first.model_revision == MODEL_REVISION
        assert first.embeddings[0].dense[0] == 0.1
        legacy = provider.embed_texts(["second"])
        assert isinstance(legacy, list) and len(calls) == 2
        assert legacy[0].dense[0] == 0.2
        assert first.embeddings[0].dense[0] == 0.1
        with pytest.raises(FrozenInstanceError):
            first.model_revision = None
    assert all(response.is_closed for response in responses)


@pytest.mark.parametrize("revision", [None, "a" * 40, "A" * 40, True])
def test_hybrid_provenance_method_keeps_existing_pinned_revision_guard(revision):
    provider = _provider({"model": "bge-m3-hybrid-v1", "model_revision": revision,
                          "data": [{"index": 0, "embedding": [0.25] * HYBRID_DIMENSION}]})
    with pytest.raises(HybridEmbeddingResponseError):
        provider.embed_texts_with_provenance(["question"])


def test_empty_hybrid_provenance_has_no_asserted_revision_or_http_request():
    provider = _provider({})
    calls = []
    provider._gateway_request = lambda payload: calls.append(payload)
    result = provider.embed_texts_with_provenance([])
    assert result.embeddings == () and result.model_revision is None
    assert calls == []


@pytest.mark.parametrize("status", [429, 503])
def test_hybrid_marked_refusal_is_requeueable_and_unmarked_is_not(status: int) -> None:
    from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import (
        HybridEmbeddingNotDispatched,
        HybridEmbeddingUnavailable,
    )

    for headers, requeueable in (
        ({"X-RAG-Dispatch-State": "not-dispatched", "Retry-After": "2"}, True),
        ({"Retry-After": "2"}, False),
    ):
        client = httpx.Client(transport=httpx.MockTransport(
            lambda request, headers=headers: httpx.Response(status, headers=headers, request=request)
        ))
        provider = ModalBGEHybridEmbeddingProvider(http_client=client)
        provider.gateway_url = "https://gateway.example"
        provider._gateway_request = lambda _payload: (  # type: ignore[method-assign]
            json.dumps(_payload, separators=(",", ":")).encode(), {"content-type": "application/json"}
        )
        try:
            with pytest.raises(HybridEmbeddingUnavailable) as raised:
                provider.embed_texts(["x"])
        finally:
            client.close()
        assert isinstance(raised.value, HybridEmbeddingNotDispatched) is requeueable
        if requeueable:
            assert raised.value.retry_after_seconds == 2
