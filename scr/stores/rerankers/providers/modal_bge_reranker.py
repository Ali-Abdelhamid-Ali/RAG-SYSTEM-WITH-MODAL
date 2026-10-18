"""Retired generation-gateway reranker dispatch; use LocalRetrievalClient."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass

import httpx

from scr.model_cost_ledger import paid_call_guard
from scr.shared.service_auth import (
    ServiceAuthSettings,
)

from ..reranker_interface import RerankerInterface


@dataclass(frozen=True, slots=True)
class RerankerScoreResult:
    """One response's scores and optional gateway-declared model revision."""

    scores: tuple[float, ...]
    model_revision: str | None


class ModalBGEReranker(RerankerInterface):
    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        service_auth_settings: ServiceAuthSettings | None = None,
        request_timeout_seconds: float = 120,
        gateway_url: str | None = None,
    ):
        if (
            not isinstance(request_timeout_seconds, (int, float))
            or isinstance(request_timeout_seconds, bool)
            or not math.isfinite(float(request_timeout_seconds))
            or not 1 <= float(request_timeout_seconds) <= 120
        ):
            raise ValueError("reranker request timeout must be between 1 and 120 seconds")
        self.gateway_url = (gateway_url if gateway_url is not None else os.getenv("MODEL_GATEWAY_URL", "")).strip().rstrip("/")
        self.gateway_api_key = os.getenv("MODEL_GATEWAY_API_KEY", "").strip()
        self._owns_http_client = http_client is None
        self._service_auth_settings = service_auth_settings
        self._http = http_client or httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(float(request_timeout_seconds), connect=min(10, float(request_timeout_seconds)), pool=5),
        )

    def _validate_gateway(self) -> None:
        try:
            url = httpx.URL(self.gateway_url)
        except httpx.InvalidURL:
            raise RuntimeError("MODEL_GATEWAY_URL is invalid") from None
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
            raise RuntimeError("MODEL_GATEWAY_URL must be an HTTP(S) base URL without credentials, query or fragment")

    def validate_configuration(self) -> None:
        """Validate URL and service-auth material without dispatching a rerank."""

        self._validate_gateway()
        self._gateway_request({"model": "bge-reranker-v2-m3", "query": "configured", "documents": ["configured"]})

    def close(self) -> None:
        if self._owns_http_client:
            self._http.close()

    def _gateway_request(self, payload: dict[str, object]) -> tuple[bytes, dict[str, str]]:
        del payload  # Legacy inputs never reach an I/O boundary.
        raise RuntimeError("legacy_retrieval_gateway_retired: use_LocalRetrievalClient")

    def score(self, query: str, documents: list[str]) -> list[float]:
        return list(self.score_with_provenance(query, documents).scores)

    def score_with_provenance(self, query: str, documents: list[str]) -> RerankerScoreResult:
        if not documents:
            return RerankerScoreResult((), None)
        self._validate_gateway()
        # Reserve before the paid dispatch and settle after it. With a
        # configured ledger that is exhausted, expired or invalid, this refuses
        # with a typed ``PaidCallRefused`` and no request is ever built or
        # sent; with no ledger configured (M4.12) the call runs unmetered and
        # is only counted.
        with paid_call_guard("rerank", site="rerank"):
            return self._score_within_budget(query, documents)

    def _score_within_budget(self, query: str, documents: list[str]) -> RerankerScoreResult:
        del query, documents  # Legacy inputs never reach an I/O boundary.
        raise RuntimeError("legacy_retrieval_gateway_retired: use_LocalRetrievalClient")
