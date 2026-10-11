from __future__ import annotations

import math

import numpy as np

import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.bge_m3_hybrid_inference.http_server import (
    DENSE_DIMENSION,
    MAX_REQUEST_BYTES,
    MODEL_NAME,
    HybridEmbeddingService,
    MAX_LENGTH,
    _read_bounded_body,
    create_app,
)


class _Vector:
    def __init__(self, values):
        self._values = values

    def tolist(self):
        return self._values


class _Model:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def encode(self, texts, **kwargs):
        self.calls.append((texts, kwargs))
        return self.result


def test_returns_actual_dense_and_sparse_shapes_from_model_output() -> None:
    model = _Model({"dense_vecs": _Vector([[0.1] * DENSE_DIMENSION]), "lexical_weights": [{"9": 0.4, "2": 0.3}]})
    service = HybridEmbeddingService(model)

    response = service.embed({"model": MODEL_NAME, "input": "myopia"})

    assert response["data"] == [{
        "index": 0,
        "embedding": [0.1] * DENSE_DIMENSION,
        "sparse_embedding": {"indices": [2, 9], "values": [0.3, 0.4]},
    }]
    assert model.calls[0][1] == {"batch_size": 1, "max_length": 8192, "return_dense": True, "return_sparse": True, "return_colbert_vecs": False}


def test_rejects_nonfinite_dense_or_sparse_values() -> None:
    model = _Model({"dense_vecs": [[math.nan] * DENSE_DIMENSION], "lexical_weights": [{}]})
    with pytest.raises(RuntimeError, match="invalid hybrid"):
        HybridEmbeddingService(model).embed({"model": MODEL_NAME, "input": ["myopia"]})


@pytest.mark.parametrize("scalar", [np.float16(0.1), np.float32(0.1), np.float64(0.1)])
def test_accepts_finite_numpy_scalars_from_flag_embedding(scalar) -> None:
    model = _Model({
        "dense_vecs": [[scalar] * DENSE_DIMENSION],
        "lexical_weights": [{"7": scalar}],
    })

    result = HybridEmbeddingService(model).embed({"model": MODEL_NAME, "input": "myopia"})

    assert result["data"][0]["sparse_embedding"]["indices"] == [7]
    assert result["data"][0]["sparse_embedding"]["values"][0] == pytest.approx(float(scalar))


@pytest.mark.parametrize(
    "weights",
    [
        {True: 0.1},
        {1.5: 0.1},
        {"01": 0.1},
        {"-1": 0.1},
        {2**32: 0.1},
        {"1": -0.1},
        {"1": math.nan},
    ],
)
def test_rejects_noncanonical_or_invalid_sparse_token_weights(weights) -> None:
    model = _Model({"dense_vecs": [[0.1] * DENSE_DIMENSION], "lexical_weights": [weights]})
    with pytest.raises(RuntimeError, match="invalid hybrid"):
        HybridEmbeddingService(model).embed({"model": MODEL_NAME, "input": "myopia"})


def test_rejects_input_that_would_truncate_model_context() -> None:
    model = _Model({"dense_vecs": [[0.1] * DENSE_DIMENSION], "lexical_weights": [{}]})
    with pytest.raises(ValueError, match="exceeds model context"):
        HybridEmbeddingService(model, token_counter=lambda _text: MAX_LENGTH + 1).embed(
            {"model": MODEL_NAME, "input": "myopia"}
        )


def test_keeps_a_valid_dense_vector_when_flag_embedding_has_no_lexical_weights() -> None:
    model = _Model({"dense_vecs": [[0.1] * DENSE_DIMENSION], "lexical_weights": [{}]})

    result = HybridEmbeddingService(model).embed({"model": MODEL_NAME, "input": "..."})

    assert result["data"] == [{"index": 0, "embedding": [0.1] * DENSE_DIMENSION}]


def test_loader_uses_the_sibling_provenance_module_for_the_standalone_server(monkeypatch, tmp_path) -> None:
    import sys
    import types
    import scr.gpu_modal.bge_m3_hybrid_inference.http_server as server

    provenance = types.ModuleType("model_provenance")
    called = []
    provenance.validate_pinned_model_provenance = lambda path: called.append(path)
    flag_embedding = types.ModuleType("FlagEmbedding")
    flag_embedding.BGEM3FlagModel = lambda *_args, **_kwargs: types.SimpleNamespace(
        tokenizer=lambda *_args, **_kwargs: {"input_ids": [1]},
    )
    transformers = types.ModuleType("transformers")
    transformers.AutoConfig = types.SimpleNamespace(
        from_pretrained=lambda *_args, **_kwargs: types.SimpleNamespace(max_position_embeddings=MAX_LENGTH),
    )
    monkeypatch.setitem(sys.modules, "model_provenance", provenance)
    monkeypatch.setitem(sys.modules, "FlagEmbedding", flag_embedding)
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    monkeypatch.setenv("MODEL_PATH", str(tmp_path))

    assert isinstance(server.load_service(), HybridEmbeddingService)
    assert called == [tmp_path]


def test_http_rejects_declared_oversize_before_model_execution() -> None:
    model = _Model({"dense_vecs": [[0.1] * DENSE_DIMENSION], "lexical_weights": [{}]})
    app = create_app(HybridEmbeddingService(model))
    with TestClient(app) as client:
        response = client.post("/v1/hybrid/embeddings", content=b"{}", headers={"content-length": str(MAX_REQUEST_BYTES + 1)})
    assert response.status_code == 413
    assert model.calls == []


@pytest.mark.anyio
async def test_bounded_reader_rejects_chunked_oversize_without_content_length() -> None:
    class _Request:
        headers: dict[str, str] = {}

        async def stream(self):
            yield b"x" * (MAX_REQUEST_BYTES + 1)

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        await _read_bounded_body(_Request())
    assert error.value.status_code == 413
