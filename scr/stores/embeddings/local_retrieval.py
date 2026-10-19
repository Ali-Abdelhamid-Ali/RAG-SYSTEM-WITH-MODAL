"""Pinned private Host3 retrieval HTTP contract, independent of generation.

    POST /v1/embeddings          {model,input,priority,...pins}
    POST /v1/hybrid/embeddings   {model,input,priority,...pins}
    POST /v1/rerank             {model,query,documents,priority,...pins}

All responses echo model, model_digest and tokenizer_digest; embeddings also
echo normalization. data uses explicit zero-based indexes, never response order.
Only a separately provisioned local-retrieval bearer credential is accepted.
WP6 must enforce the same pins, limits and interactive/batch admission policy.
"""

from __future__ import annotations

import json
import math
import os
import ssl
from dataclasses import dataclass
from typing import Mapping

import httpx


class LocalRetrievalUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class LocalPins:
    model: str
    model_digest: str
    tokenizer_digest: str
    normalization: str = "l2"
    dimension: int = 1024

    def __post_init__(self):
        for pin in (self.model_digest, self.tokenizer_digest):
            if len(pin) != 64 or any(c not in "0123456789abcdef" for c in pin):
                raise ValueError("local_digest_pin_required")
        if self.model not in {"bge-m3", "bge-reranker-v2-m3"} or self.normalization not in {"l2", "none"} or self.dimension != 1024:
            raise ValueError("local_pins_invalid")


@dataclass(frozen=True)
class LocalHybridEmbedding:
    dense: tuple[float, ...]
    sparse_indices: tuple[int, ...]
    sparse_values: tuple[float, ...]


class LocalRetrievalClient:
    MAX_TEXT_TOKENS = 8192
    MAX_BATCH_TOKENS = 16384
    MAX_INPUTS = 16
    MAX_BODY_BYTES = 98304

    def __init__(self, *, base_url: str, approved_origin: str, credential: str, pins: LocalPins, http_client=None, allow_private_http=False, token_counter=None):
        try:
            url, origin = httpx.URL(base_url), httpx.URL(approved_origin)
        except httpx.InvalidURL:
            raise ValueError("local_origin_invalid") from None
        if (
            url.scheme not in ({"http", "https"} if allow_private_http else {"https"})
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or url.path not in {"", "/"}
            or (url.scheme, url.host, url.port) != (origin.scheme, origin.host, origin.port)
            or origin.userinfo
            or origin.query
            or origin.fragment
            or origin.path not in {"", "/"}
        ):
            raise ValueError("approved_local_origin_required")
        if not isinstance(credential, str) or len(credential) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in credential):
            raise ValueError("local_retrieval_credential_required")
        self._url, self._credential, self.pins = str(url).rstrip("/"), credential, pins
        self.model_digest, self.tokenizer_digest = pins.model_digest, pins.tokenizer_digest
        self._owned = http_client is None
        self._http = http_client or httpx.Client(timeout=httpx.Timeout(60, connect=5), follow_redirects=False, trust_env=False, verify=ssl.create_default_context(cafile=os.getenv("SSL_CERT_FILE")))
        # UTF-8 byte count plus special tokens is a conservative upper bound.
        # A supplied exact tokenizer must advertise the pinned artifact digest.
        if token_counter is not None and getattr(token_counter, "tokenizer_digest", None) != pins.tokenizer_digest:
            raise ValueError("batch_tokenizer_pin_mismatch")
        self._tokens = token_counter or (lambda s: len(s.encode("utf-8")) + 2)

    def close(self):
        if self._owned:
            self._http.close()

    def _body(self, payload, priority):
        if priority not in {"interactive", "batch"}:
            raise ValueError("priority_invalid")
        result = {**payload, "priority": priority, "model": self.pins.model, "model_digest": self.pins.model_digest, "tokenizer_digest": self.pins.tokenizer_digest}
        if "input" in payload:
            result["normalization"] = self.pins.normalization
        raw = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > self.MAX_BODY_BYTES:
            raise ValueError("local_request_size_invalid")
        return raw

    def _request(self, path, payload, *, priority, count):
        body = self._body(payload, priority)
        try:
            response = self._http.post(
                self._url + path,
                content=body,
                headers=self._headers(path, body, priority),
                follow_redirects=False,
                timeout=60,
            )
        except httpx.HTTPError:
            raise LocalRetrievalUnavailable("local_retrieval_unavailable") from None
        try:
            if response.status_code != 200:
                raise LocalRetrievalUnavailable("local_retrieval_refused")
            payload = response.json()
            if (
                not isinstance(payload, dict)
                or payload.get("model") != self.pins.model
                or payload.get("model_digest") != self.pins.model_digest
                or payload.get("tokenizer_digest") != self.pins.tokenizer_digest
                or (path != "/v1/rerank" and payload.get("normalization") != self.pins.normalization)
            ):
                raise ValueError
            data = payload["data"]
            if not isinstance(data, list) or len(data) != count or any(not isinstance(d, dict) or type(d.get("index")) is not int for d in data):
                raise ValueError
            ordered = sorted(data, key=lambda item: item["index"])
            if [d["index"] for d in ordered] != list(range(count)):
                raise ValueError
            return ordered
        except (KeyError, TypeError, ValueError):
            raise LocalRetrievalUnavailable("local_retrieval_response_invalid") from None
        finally:
            response.close()

    def _headers(self, _path, _body, priority):
        return {"authorization": "Bearer " + self._credential, "content-type": "application/json", "x-raven-priority": priority, "x-retrieval-priority": priority}

    def _text_tokens(self, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("local_text_invalid")
        count = self._tokens(value)
        if type(count) is not int or not 0 < count <= self.MAX_TEXT_TOKENS:
            raise ValueError("local_token_limit")
        return count

    def _vector(self, raw):
        if not isinstance(raw, list) or len(raw) != self.pins.dimension or any(type(v) not in {int, float} or not math.isfinite(v) for v in raw):
            raise LocalRetrievalUnavailable("local_vector_invalid")
        return tuple(float(v) for v in raw)

    def embed_texts(self, texts, *, priority="interactive", hybrid=False):
        if self.pins.model != "bge-m3":
            raise ValueError("embedding_model_required")
        if not texts:
            return []
        if len(texts) > self.MAX_INPUTS or sum(self._text_tokens(t) for t in texts) > self.MAX_BATCH_TOKENS:
            raise ValueError("local_batch_token_limit")
        data = self._request("/v1/hybrid/embeddings" if hybrid else "/v1/embeddings", {"input": list(texts)}, priority=priority, count=len(texts))
        result = []
        for row in data:
            dense = self._vector(row.get("embedding"))
            if not hybrid:
                result.append(dense)
                continue
            sparse = row.get("sparse_embedding")
            if not isinstance(sparse, dict):
                raise LocalRetrievalUnavailable("local_sparse_invalid")
            indices, values = sparse.get("indices"), sparse.get("values")
            if (
                not isinstance(indices, list)
                or not isinstance(values, list)
                or len(indices) != len(values)
                or any(type(i) is not int or not 0 <= i <= 2**32 - 1 for i in indices)
                or indices != sorted(set(indices))
                or any(type(v) not in {int, float} or not math.isfinite(v) or v < 0 for v in values)
            ):
                raise LocalRetrievalUnavailable("local_sparse_invalid")
            result.append(LocalHybridEmbedding(dense, tuple(indices), tuple(values)))
        return result

    def embed_documents(self, texts: Mapping[str, str], *, priority="batch", hybrid=False):
        # Plan ALL chunks before any dispatch: an overlong final chunk does
        # not leave a partially embedded document or silently get truncated.
        batches, batch, tokens = [], [], 0
        for identifier, value in texts.items():
            count = self._text_tokens(value)
            trial = [*(t for _, t in batch), value]
            byte_limit = len(json.dumps({"input": trial}, ensure_ascii=False).encode()) + 512
            if batch and (tokens + count > self.MAX_BATCH_TOKENS or len(batch) == self.MAX_INPUTS or byte_limit > self.MAX_BODY_BYTES):
                batches.append(batch)
                batch, tokens = [], 0
            batch.append((identifier, value))
            tokens += count
            self._body({"input": [t for _, t in batch]}, priority)
        if batch:
            batches.append(batch)
        result = {}
        for batch in batches:
            embeddings = self.embed_texts([value for _, value in batch], priority=priority, hybrid=hybrid)
            result.update((identifier, vector) for (identifier, _), vector in zip(batch, embeddings, strict=True))
        return result

    def score(self, query, documents, *, priority="interactive"):
        if self.pins.model != "bge-reranker-v2-m3":
            raise ValueError("reranker_model_required")
        if not documents:
            return []
        query_tokens = self._text_tokens(query)
        if len(documents) > 100 or any(query_tokens + self._text_tokens(d) > self.MAX_TEXT_TOKENS for d in documents):
            raise ValueError("local_rerank_limit")
        data = self._request("/v1/rerank", {"query": query, "documents": list(documents)}, priority=priority, count=len(documents))
        scores = [d.get("relevance_score") for d in data]
        if any(type(v) not in {int, float} or not math.isfinite(v) for v in scores):
            raise LocalRetrievalUnavailable("local_scores_invalid")
        return [float(v) for v in scores]
