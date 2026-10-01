"""Application-side BGE client that communicates only with the model gateway."""

from __future__ import annotations

import os

import httpx

from ..EmbeddingInterface import EmbeddingInterface


class ModalBGEEmbeddingProvider(EmbeddingInterface):
    """Delegates embeddings to the authenticated gateway, never to Modal."""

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

    def embed_query(self, text: str) -> list[float]:
        if not text.strip():
            raise ValueError("Cannot embed an empty query")
        return self.embed_texts([text])[0]

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        self._validate_gateway()
        try:
            response = self._http.post(
                f"{self.gateway_url}/v1/embeddings",
                json={"model": "bge-m3", "input": texts},
                headers={"Authorization": f"Bearer {self.gateway_api_key}"},
            )
        except httpx.HTTPError as error:
            raise RuntimeError("BGE gateway is unreachable") from error
        try:
            if response.status_code != 200:
                raise RuntimeError(f"BGE gateway request failed with status {response.status_code}")
            data = response.json()["data"]
            vectors = [item["embedding"] for item in sorted(data, key=lambda item: item["index"])]
            if len(vectors) != len(texts) or any(not isinstance(vector, list) for vector in vectors):
                raise ValueError("unexpected embedding count")
            return vectors
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("BGE gateway response is invalid") from error
        finally:
            response.close()
