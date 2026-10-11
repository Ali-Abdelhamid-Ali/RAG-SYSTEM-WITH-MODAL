"""Bounded FastAPI HTTP surface for the BGE cross-encoder Modal service.

The Modal endpoint stays authenticated. This server accepts only the narrow
contract forwarded by the signed isolated Gateway; it never logs query or
document content.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import math
import os
from pathlib import Path
from typing import Protocol

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

MODEL_NAME = "bge-reranker-v2-m3"
DEFAULT_MAX_DOCUMENTS = 16
DEFAULT_BATCH_SIZE = 4
MODEL_MAX_LENGTH = 8192
MAX_REQUEST_BYTES = 256 * 1024
MAX_TEXT_CHARACTERS = 64 * 1024
BODY_READ_TIMEOUT_SECONDS = 5.0


class _Scorer(Protocol):
    def compute_score(
        self, pairs: list[list[str]], *, batch_size: int, max_length: int
    ) -> float | list[float]: ...


def _positive_int(name: str, default: int, *, maximum: int | None = None) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError as error:
        raise RuntimeError(f"{name} must be an integer") from error
    if value <= 0 or (maximum is not None and value > maximum):
        raise RuntimeError(f"{name} is outside its supported range")
    return value


class RerankerService:
    """Validate input and synchronously score a bounded cross-encoder batch."""

    def __init__(
        self,
        scorer: _Scorer,
        *,
        max_documents: int = DEFAULT_MAX_DOCUMENTS,
        batch_size: int = DEFAULT_BATCH_SIZE,
        token_counter: Callable[[str, str], int] | None = None,
    ) -> None:
        if not 1 <= max_documents <= DEFAULT_MAX_DOCUMENTS:
            raise ValueError("max_documents is outside the supported range")
        if not 1 <= batch_size <= max_documents:
            raise ValueError("batch_size is outside the supported range")
        self._scorer = scorer
        self._max_documents = max_documents
        self._batch_size = batch_size
        self._token_counter = token_counter

    def score(self, payload: object) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise ValueError("request must be an object")
        if payload.get("model") != MODEL_NAME:
            raise ValueError("unsupported model")
        query = payload.get("query")
        documents = payload.get("documents")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a nonempty string")
        if not isinstance(documents, list) or not 1 <= len(documents) <= self._max_documents:
            raise ValueError("documents count is invalid")
        if any(not isinstance(document, str) or not document.strip() for document in documents):
            raise ValueError("documents must contain nonempty strings")
        if len(query) + sum(len(document) for document in documents) > MAX_TEXT_CHARACTERS:
            raise ValueError("request text is too large")
        if self._token_counter is not None and any(
            self._token_counter(query, document) > MODEL_MAX_LENGTH for document in documents
        ):
            # Reject rather than let an internal default truncation alter a
            # source chunk without an explicit caller-visible refusal.
            raise ValueError("a query-document pair exceeds reranker context")

        raw_scores = self._scorer.compute_score(
            [[query, document] for document in documents],
            batch_size=self._batch_size,
            max_length=MODEL_MAX_LENGTH,
        )
        if isinstance(raw_scores, bool):
            raise RuntimeError("model returned invalid scores")
        raw_values = [raw_scores] if isinstance(raw_scores, (int, float)) else raw_scores
        if not isinstance(raw_values, list) or any(
            not isinstance(score, (int, float)) or isinstance(score, bool) for score in raw_values
        ):
            raise RuntimeError("model returned invalid scores")
        scores = [float(score) for score in raw_values]
        if len(scores) != len(documents) or any(not math.isfinite(score) for score in scores):
            raise RuntimeError("model returned invalid scores")
        return {
            "model": MODEL_NAME,
            "data": [
                {"index": index, "relevance_score": score}
                for index, score in enumerate(scores)
            ],
        }


def load_service() -> RerankerService:
    from FlagEmbedding import FlagReranker
    from transformers import AutoConfig

    model_path = Path(os.environ.get("MODEL_PATH", "/models/source/bge-reranker-v2-m3"))
    if not model_path.is_dir():
        raise RuntimeError("reranker model directory is unavailable")
    model_config = AutoConfig.from_pretrained(str(model_path), local_files_only=True)
    if int(getattr(model_config, "max_position_embeddings", 0)) < MODEL_MAX_LENGTH:
        raise RuntimeError("reranker model does not support the configured context length")
    scorer = FlagReranker(str(model_path), use_fp16=True)
    tokenizer = scorer.tokenizer

    def pair_token_count(query: str, document: str) -> int:
        encoded = tokenizer(query, document, add_special_tokens=True, truncation=False)
        return len(encoded["input_ids"])

    return RerankerService(
        scorer,
        max_documents=_positive_int("RERANKER_MAX_DOCUMENTS", DEFAULT_MAX_DOCUMENTS, maximum=DEFAULT_MAX_DOCUMENTS),
        batch_size=_positive_int("RERANKER_BATCH_SIZE", DEFAULT_BATCH_SIZE, maximum=DEFAULT_MAX_DOCUMENTS),
        token_counter=pair_token_count,
    )


async def _read_bounded_body(request: Request) -> bytes:
    """Read chunked input without trusting a declared Content-Length."""

    chunks: list[bytes] = []
    total = 0
    try:
        async with asyncio.timeout(BODY_READ_TIMEOUT_SECONDS):
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_REQUEST_BYTES:
                    raise HTTPException(status_code=413, detail="request is too large")
                chunks.append(chunk)
    except TimeoutError:
        raise HTTPException(status_code=408, detail="request body timed out") from None
    return b"".join(chunks)


def create_app(service: RerankerService, *, max_inflight: int = 1) -> FastAPI:
    if not 1 <= max_inflight <= DEFAULT_MAX_DOCUMENTS:
        raise ValueError("max_inflight is outside the supported range")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service
    app.state.inflight = asyncio.Semaphore(max_inflight)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "model": MODEL_NAME}

    @app.post("/v1/rerank")
    async def rerank(request: Request) -> dict[str, object]:
        raw_length = request.headers.get("content-length")
        try:
            declared_length = int(raw_length) if raw_length is not None else None
        except ValueError:
            declared_length = None
        if declared_length is not None and not 0 <= declared_length <= MAX_REQUEST_BYTES:
            raise HTTPException(status_code=413, detail="request is too large")
        body = await _read_bounded_body(request)
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="invalid rerank request") from None
        try:
            await asyncio.wait_for(app.state.inflight.acquire(), timeout=0.05)
        except TimeoutError:
            raise HTTPException(status_code=429, detail="reranker is busy") from None
        try:
            return await run_in_threadpool(app.state.service.score, payload)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid rerank request") from None
        except Exception:
            # Model/provider failures remain opaque at this service boundary.
            raise HTTPException(status_code=503, detail="reranker unavailable") from None
        finally:
            app.state.inflight.release()

    return app


def main() -> None:
    port = _positive_int("PORT", 8000, maximum=65535)
    max_inflight = _positive_int("RERANKER_MAX_INFLIGHT", 1, maximum=DEFAULT_MAX_DOCUMENTS)
    uvicorn.run(create_app(load_service(), max_inflight=max_inflight), host="0.0.0.0", port=port, proxy_headers=False)


if __name__ == "__main__":
    main()
