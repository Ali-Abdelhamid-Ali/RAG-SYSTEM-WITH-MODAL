"""Application-side BGE reranker client that communicates only with the gateway."""

from __future__ import annotations

import os

import httpx

from ..reranker_interface import RerankerInterface


class ModalBGEReranker(RerankerInterface):
    def __init__(self, *, http_client: httpx.Client | None = None):
        self.gateway_url = os.getenv("MODEL_GATEWAY_URL", "").strip().rstrip("/")
        self.gateway_api_key = os.getenv("MODEL_GATEWAY_API_KEY", "").strip()
        self._owns_http_client = http_client is None
        self._http = http_client or httpx.Client(
            follow_redirects=False, timeout=httpx.Timeout(120, connect=10, pool=5)
        )

    def _validate_gateway(self) -> None:
        try:
            url = httpx.URL(self.gateway_url)
        except httpx.InvalidURL:
            raise RuntimeError("MODEL_GATEWAY_URL is invalid") from None
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
            raise RuntimeError("MODEL_GATEWAY_URL must be an HTTP(S) base URL without credentials, query or fragment")
        if not self.gateway_api_key or any(character in self.gateway_api_key for character in "\r\n"):
            raise RuntimeError("MODEL_GATEWAY_API_KEY is required")

    def close(self) -> None:
        if self._owns_http_client:
            self._http.close()

    def score(self, query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []
        self._validate_gateway()
        try:
            response = self._http.post(
                f"{self.gateway_url}/v1/rerank",
                json={"model": "bge-reranker-v2-m3", "query": query, "documents": documents},
                headers={"Authorization": f"Bearer {self.gateway_api_key}"},
            )
        except httpx.HTTPError as error:
            raise RuntimeError("Reranker gateway is unreachable") from error
        try:
            if response.status_code != 200:
                raise RuntimeError(f"Reranker gateway request failed with status {response.status_code}")
            payload = response.json()
            data = payload if isinstance(payload, list) else payload.get("data") or payload.get("results")
            if not isinstance(data, list):
                raise ValueError("missing rerank results")
            scores = [item.get("relevance_score", item.get("score")) for item in sorted(data, key=lambda item: item["index"])]
            if len(scores) != len(documents) or any(not isinstance(score, (int, float)) for score in scores):
                raise ValueError("unexpected reranker score count")
            return [float(score) for score in scores]
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("Reranker gateway response is invalid") from error
        finally:
            response.close()
