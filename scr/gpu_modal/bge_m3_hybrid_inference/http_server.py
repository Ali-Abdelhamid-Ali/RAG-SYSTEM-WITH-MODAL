"""Bounded dense+sparse BGE-M3 endpoint for an isolated signed Gateway."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import math
from numbers import Integral, Real
import os
from pathlib import Path
from typing import Any, Protocol

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
try:  # Package import in tests and local tools.
    from .model_provenance import MODEL_REVISION
except ImportError:  # Modal executes this file directly from /app.
    from model_provenance import MODEL_REVISION

MODEL_NAME = "bge-m3-hybrid-v1"
DENSE_DIMENSION = 1024
MAX_INPUTS = 16
BATCH_SIZE = 4
MAX_REQUEST_BYTES = 256 * 1024
MAX_TEXT_CHARACTERS = 64 * 1024
MAX_LENGTH = 8192
BODY_READ_TIMEOUT_SECONDS = 5.0


class _Model(Protocol):
    def encode(self, texts: list[str], **kwargs: object) -> dict[str, object]: ...


class _Tokenizer(Protocol):
    def __call__(self, text: str, *, add_special_tokens: bool, truncation: bool) -> dict[str, object]: ...


def _positive_int(name: str, default: int, *, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as error:
        raise RuntimeError(f"{name} must be an integer") from error
    if not 1 <= value <= maximum:
        raise RuntimeError(f"{name} is outside its supported range")
    return value


class HybridEmbeddingService:
    def __init__(
        self,
        model: _Model,
        *,
        max_inputs: int = MAX_INPUTS,
        batch_size: int = BATCH_SIZE,
        token_counter: Callable[[str], int] | None = None,
    ) -> None:
        if not 1 <= max_inputs <= MAX_INPUTS or not 1 <= batch_size <= max_inputs:
            raise ValueError("hybrid batch bounds are invalid")
        self._model = model
        self._max_inputs = max_inputs
        self._batch_size = batch_size
        self._token_counter = token_counter

    def embed(self, payload: object) -> dict[str, object]:
        if not isinstance(payload, dict) or payload.get("model") != MODEL_NAME:
            raise ValueError("unsupported model")
        texts = payload.get("input")
        if isinstance(texts, str):
            texts = [texts]
        if (
            not isinstance(texts, list)
            or not 1 <= len(texts) <= self._max_inputs
            or any(not isinstance(text, str) or not text.strip() for text in texts)
            or sum(len(text) for text in texts) > MAX_TEXT_CHARACTERS
        ):
            raise ValueError("invalid embedding input")
        if self._token_counter is not None and any(
            self._token_counter(text) > MAX_LENGTH for text in texts
        ):
            raise ValueError("an embedding input exceeds model context")
        encoded = self._model.encode(
            texts,
            batch_size=min(self._batch_size, len(texts)),
            max_length=MAX_LENGTH,
            return_dense=True,
            return_sparse=True,
            return_colbert_vecs=False,
        )
        dense = encoded.get("dense_vecs")
        if hasattr(dense, "tolist"):
            dense = dense.tolist()
        sparse = encoded.get("lexical_weights")
        if not isinstance(dense, list) or not isinstance(sparse, list) or len(dense) != len(texts) or len(sparse) != len(texts):
            raise RuntimeError("model returned invalid hybrid vectors")
        return {
            "object": "list",
            "model": MODEL_NAME,
            "model_revision": MODEL_REVISION,
            "data": [self._entry(index, vector, weights) for index, (vector, weights) in enumerate(zip(dense, sparse, strict=True))],
        }

    @staticmethod
    def _entry(index: int, vector: object, weights: object) -> dict[str, object]:
        values = vector.tolist() if hasattr(vector, "tolist") else vector
        if (
            not isinstance(values, list)
            or len(values) != DENSE_DIMENSION
            or any(not isinstance(value, Real) or isinstance(value, bool) or not math.isfinite(float(value)) for value in values)
            or not isinstance(weights, dict)
        ):
            raise RuntimeError("model returned invalid hybrid vectors")
        sparse_pairs: list[tuple[int, float]] = []
        for key, value in weights.items():
            if isinstance(key, bool) or not isinstance(key, (str, Integral)):
                raise RuntimeError("model returned invalid hybrid vectors")
            if isinstance(key, str):
                if not key.isascii() or not key.isdecimal() or (len(key) > 1 and key.startswith("0")):
                    raise RuntimeError("model returned invalid hybrid vectors")
                token_id = int(key)
            else:
                token_id = key
            if (
                not 0 <= token_id <= 2**32 - 1
                or not isinstance(value, Real)
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                or float(value) < 0
            ):
                raise RuntimeError("model returned invalid hybrid vectors")
            sparse_pairs.append((token_id, float(value)))
        sparse_pairs.sort()
        if len({token_id for token_id, _value in sparse_pairs}) != len(sparse_pairs):
            raise RuntimeError("model returned invalid hybrid vectors")
        return {
            "index": index,
            "embedding": [float(value) for value in values],
            # Some valid punctuation-only inputs produce no lexical weights.
            # Dense retrieval remains valid; omitting sparse data lets the
            # caller make an explicit dense-only decision instead of inventing
            # a sparse match or rejecting usable content.
            **({
                "sparse_embedding": {
                    "indices": [token_id for token_id, _value in sparse_pairs],
                    "values": [value for _token_id, value in sparse_pairs],
                }
            } if sparse_pairs else {}),
        }


def load_service() -> HybridEmbeddingService:
    from FlagEmbedding import BGEM3FlagModel
    from transformers import AutoConfig
    # This module is intentionally executed as ``python /app/http_server.py``
    # inside the Modal image, so use the sibling module copied into that image
    # rather than a package-relative import.
    from model_provenance import validate_pinned_model_provenance

    model_path = Path(os.environ.get("MODEL_PATH", "/models/source/bge-m3-hybrid-5617a9f61b028005"))
    if not model_path.is_dir():
        raise RuntimeError("BGE-M3 model directory is unavailable")
    validate_pinned_model_provenance(model_path)
    model_config = AutoConfig.from_pretrained(str(model_path), local_files_only=True)
    if int(getattr(model_config, "max_position_embeddings", 0)) < MAX_LENGTH:
        raise RuntimeError("BGE-M3 model does not support the configured context length")
    model = BGEM3FlagModel(str(model_path), use_fp16=True)
    tokenizer: _Tokenizer = model.tokenizer

    def token_count(text: str) -> int:
        encoded = tokenizer(text, add_special_tokens=True, truncation=False)
        return len(encoded["input_ids"])

    return HybridEmbeddingService(
        model,
        max_inputs=_positive_int("HYBRID_BGE_MAX_INPUTS", MAX_INPUTS, maximum=MAX_INPUTS),
        batch_size=_positive_int("HYBRID_BGE_BATCH_SIZE", BATCH_SIZE, maximum=MAX_INPUTS),
        token_counter=token_count,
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


def create_app(service: HybridEmbeddingService, *, max_inflight: int = 1) -> FastAPI:
    if not 1 <= max_inflight <= MAX_INPUTS:
        raise ValueError("max_inflight is outside the supported range")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.service = service
    app.state.inflight = asyncio.Semaphore(max_inflight)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "model": MODEL_NAME}

    @app.post("/v1/hybrid/embeddings")
    async def embeddings(request: Request) -> dict[str, object]:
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
            raise HTTPException(status_code=400, detail="invalid embedding request") from None
        try:
            await asyncio.wait_for(app.state.inflight.acquire(), timeout=0.05)
        except TimeoutError:
            raise HTTPException(status_code=429, detail="hybrid embedding service is busy") from None
        try:
            return await run_in_threadpool(app.state.service.embed, payload)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid embedding request") from None
        except Exception:
            raise HTTPException(status_code=503, detail="hybrid embedding service unavailable") from None
        finally:
            app.state.inflight.release()

    return app


def main() -> None:
    port = _positive_int("PORT", 8000, maximum=65535)
    max_inflight = _positive_int("HYBRID_BGE_MAX_INFLIGHT", 1, maximum=MAX_INPUTS)
    uvicorn.run(create_app(load_service(), max_inflight=max_inflight), host="0.0.0.0", port=port, proxy_headers=False)


if __name__ == "__main__":
    main()
