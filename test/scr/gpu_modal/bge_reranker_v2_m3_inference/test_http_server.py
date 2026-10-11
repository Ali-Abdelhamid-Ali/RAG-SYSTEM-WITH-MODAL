from __future__ import annotations

import math
import time

import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.bge_reranker_v2_m3_inference.http_server import (
    MAX_REQUEST_BYTES,
    MODEL_MAX_LENGTH,
    MODEL_NAME,
    RerankerService,
    _read_bounded_body,
    create_app,
)


class _Scorer:
    def __init__(self, result: float | list[float], *, delay: float = 0) -> None:
        self.result = result
        self.delay = delay
        self.calls: list[tuple[list[list[str]], int, int]] = []

    def compute_score(
        self, pairs: list[list[str]], *, batch_size: int, max_length: int
    ) -> float | list[float]:
        self.calls.append((pairs, batch_size, max_length))
        if self.delay:
            time.sleep(self.delay)
        return self.result


def _payload() -> dict[str, object]:
    return {"model": MODEL_NAME, "query": "query", "documents": ["one", "two"]}


def test_scores_explicit_8192_token_context_in_bounded_batches() -> None:
    scorer = _Scorer([0.5, -0.25])
    service = RerankerService(scorer, max_documents=2, batch_size=2)

    result = service.score(_payload())

    assert result == {
        "model": MODEL_NAME,
        "data": [
            {"index": 0, "relevance_score": 0.5},
            {"index": 1, "relevance_score": -0.25},
        ],
    }
    assert scorer.calls == [([['query', 'one'], ['query', 'two']], 2, MODEL_MAX_LENGTH)]


@pytest.mark.parametrize(
    "payload",
    [
        {"model": "other", "query": "q", "documents": ["one"]},
        {"model": MODEL_NAME, "query": "", "documents": ["one"]},
        {"model": MODEL_NAME, "query": "q", "documents": []},
        {"model": MODEL_NAME, "query": "q", "documents": ["one"] * 17},
    ],
)
def test_rejects_unbounded_or_wrong_model_requests(payload: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        RerankerService(_Scorer([0.1]), max_documents=16).score(payload)


def test_rejects_pair_that_would_truncate_model_context() -> None:
    with pytest.raises(ValueError, match="exceeds reranker context"):
        RerankerService(
            _Scorer([0.1]), token_counter=lambda _query, _document: MODEL_MAX_LENGTH + 1
        ).score({"model": MODEL_NAME, "query": "q", "documents": ["one"]})


@pytest.mark.parametrize("scores", [[math.nan], [True]])
def test_rejects_nonfinite_or_boolean_model_scores(scores: list[object]) -> None:
    with pytest.raises(RuntimeError, match="invalid scores"):
        RerankerService(_Scorer(scores)).score(
            {"model": MODEL_NAME, "query": "q", "documents": ["one"]}
        )


def test_http_endpoint_rejects_oversized_declared_body_before_json_parse() -> None:
    app = create_app(RerankerService(_Scorer([0.1])))
    with TestClient(app) as client:
        response = client.post(
            "/v1/rerank", content=b"{}", headers={"content-length": str(MAX_REQUEST_BYTES + 1)}
        )
    assert response.status_code == 413


def test_http_endpoint_maps_model_failure_to_safe_503() -> None:
    class _Failure:
        def compute_score(self, *_args, **_kwargs):
            raise RuntimeError("do not expose upstream text")

    app = create_app(RerankerService(_Failure()))
    with TestClient(app) as client:
        response = client.post("/v1/rerank", json={"model": MODEL_NAME, "query": "q", "documents": ["one"]})
    assert response.status_code == 503
    assert "upstream" not in response.text


def test_http_endpoint_recovers_after_a_model_error() -> None:
    class _Flaky:
        calls = 0

        def compute_score(self, _pairs, *, batch_size: int, max_length: int):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporary")
            return [0.1]

    app = create_app(RerankerService(_Flaky()))
    with TestClient(app) as client:
        first = client.post("/v1/rerank", json={"model": MODEL_NAME, "query": "q", "documents": ["one"]})
        second = client.post("/v1/rerank", json={"model": MODEL_NAME, "query": "q", "documents": ["one"]})
    assert first.status_code == 503
    assert second.status_code == 200
    assert second.json()["data"][0]["index"] == 0


def test_http_endpoint_rejects_concurrent_request_when_bounded_capacity_is_busy() -> None:
    from concurrent.futures import ThreadPoolExecutor

    app = create_app(RerankerService(_Scorer([0.1], delay=0.2)), max_inflight=1)
    payload = {"model": MODEL_NAME, "query": "q", "documents": ["one"]}

    def post() -> int:
        with TestClient(app) as client:
            return client.post("/v1/rerank", json=payload).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda _item: post(), range(2)))

    assert sorted(statuses) == [200, 429]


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
