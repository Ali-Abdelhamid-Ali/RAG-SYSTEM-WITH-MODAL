"""Application-side BGE reranker client that communicates only with the gateway."""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass

import httpx

from scr.model_gateway_settings import ModelGatewaySettings
from scr.stores.embeddings.gateway_admission import refusal_before_dispatch, with_gateway_status
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import gateway_correlation_headers
from scr.shared.service_auth import (
    ServiceAuthConfigurationError,
    ServiceAuthError,
    ServiceAuthSettings,
    ServicePurpose,
    legacy_development_mode_enabled,
    sign_service_request,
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
        max_connections: int | None = None,
    ):
        if (
            not isinstance(request_timeout_seconds, (int, float))
            or isinstance(request_timeout_seconds, bool)
            or not math.isfinite(float(request_timeout_seconds))
            or not 1 <= float(request_timeout_seconds) <= 120
        ):
            raise ValueError("reranker request timeout must be between 1 and 120 seconds")
        self.gateway_url = (gateway_url if gateway_url is not None else ModelGatewaySettings.from_environment().url).strip().rstrip("/")
        self.gateway_api_key = os.getenv("MODEL_GATEWAY_API_KEY", "").strip()
        self._owns_http_client = http_client is None
        self._service_auth_settings = service_auth_settings
        # ``max_connections`` (``RAVEN_LIBRARY_GATEWAY_MAX_CONNECTIONS``, capacity
        # plan 2026-11-09): ``None`` keeps httpx's 100, whose 5 s pool wait
        # would fail the 101st concurrent rerank of a burst.
        limits = {} if max_connections is None else {
            "limits": httpx.Limits(max_connections=max_connections, max_keepalive_connections=max_connections)
        }
        self._http = http_client or httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(float(request_timeout_seconds), connect=min(10, float(request_timeout_seconds)), pool=5),
            **limits,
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
        """Serialize once and authenticate the exact bytes sent to the gateway."""

        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        settings = self._service_auth_settings or ServiceAuthSettings.from_environment()
        if settings.mode == "signed":
            site = os.getenv("RAVEN_CHAT_SITE", "").strip()
            if not site:
                raise RuntimeError("RAVEN_CHAT_SITE is required for signed reranker gateway requests")
            # A configured primary is mandatory only when the keyring has
            # more than one eligible Gateway principal.  With exactly one,
            # leaving this unset preserves the legacy single-principal path;
            # ServiceAuthSettings then selects that unique key itself.
            key_id = os.getenv("RAVEN_CHAT_GATEWAY_KEY_ID", "").strip() or None
            try:
                return body, sign_service_request(
                    settings=settings,
                    purpose=ServicePurpose.GATEWAY,
                    site=site,
                    method="POST",
                    transport_url=f"{self.gateway_url}/v1/rerank",
                    body=body,
                    owner_user_id=None,
                    channel_id=None,
                    key_id=key_id,
                )
            except (ServiceAuthConfigurationError, ServiceAuthError) as error:
                raise RuntimeError("Reranker gateway signing is unavailable") from error
        if not legacy_development_mode_enabled():
            raise RuntimeError("Reranker gateway service authentication is not configured")
        if not self.gateway_api_key or any(character in self.gateway_api_key for character in "\r\n"):
            raise RuntimeError("MODEL_GATEWAY_API_KEY is required in development mode")
        return body, {"Authorization": f"Bearer {self.gateway_api_key}", "content-type": "application/json"}

    def score(self, query: str, documents: list[str]) -> list[float]:
        return list(self.score_with_provenance(query, documents).scores)

    def score_with_provenance(self, query: str, documents: list[str]) -> RerankerScoreResult:
        if not documents:
            return RerankerScoreResult((), None)
        self._validate_gateway()
        return self._score_request(query, documents)

    def score_groups(self, groups: list[tuple[str, list[str]]]) -> list[RerankerScoreResult]:
        """Score several (query, documents) groups in one ``/v1/rerank`` request.

        Plan 2026-11-11 wave 2.2c: the question and its rewrites/sub-questions
        are reranked together.  A grouped request the GPU server refuses as a
        request (a 4xx such as an older server without ``groups``, or one
        group's over-long pair) is retried group by group, so the caller gets
        exactly the per-group result or error it got before.  A cold or busy
        model (502/503/504/429) and a transport failure raise unchanged, so the
        dispatcher's queue wait still sees the same error.
        """

        results = [RerankerScoreResult((), None) for _ in groups]
        live = [index for index, (_query, documents) in enumerate(groups) if documents]
        if not live:
            return results
        self._validate_gateway()
        if len(live) == 1:
            results[live[0]] = self._score_request(*groups[live[0]])
            return results
        try:
            scored = self._score_grouped_request([groups[index] for index in live])
        except _GroupedRefused:
            scored = [self._score_request(*groups[index]) for index in live]
        for index, result in zip(live, scored, strict=True):
            results[index] = result
        return results

    def _score_grouped_request(self, groups: list[tuple[str, list[str]]]) -> list[RerankerScoreResult]:
        response: httpx.Response | None = None
        try:
            body, headers = self._gateway_request({
                "model": "bge-reranker-v2-m3",
                "groups": [{"query": query, "documents": documents} for query, documents in groups],
            })
            headers = {**headers, **gateway_correlation_headers()}
            response = self._http.post(f"{self.gateway_url}/v1/rerank", content=body, headers=headers)
        except httpx.HTTPError as error:
            raise RuntimeError("Reranker gateway is unreachable") from error
        try:
            if 400 <= response.status_code < 500 and response.status_code != 429:
                raise _GroupedRefused()
            if response.status_code != 200:
                raise with_gateway_status(
                    RuntimeError(f"Reranker gateway request failed with status {response.status_code}"),
                    response.status_code,
                    not_dispatched=refusal_before_dispatch(response.status_code, response.headers) is not None,
                )
            payload = response.json()
            answered = payload.get("groups") if isinstance(payload, dict) else None
            if not isinstance(answered, list) or len(answered) != len(groups):
                raise ValueError("unexpected grouped rerank response")
            revision = _revision(payload)
            return [
                RerankerScoreResult(
                    _checked_scores(item.get("data") if isinstance(item, dict) else None, len(documents)), revision,
                )
                for item, (_query, documents) in zip(answered, groups, strict=True)
            ]
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("Reranker gateway response is invalid") from error
        finally:
            if response is not None:
                response.close()

    def _score_request(self, query: str, documents: list[str]) -> RerankerScoreResult:
        response: httpx.Response | None = None
        try:
            body, headers = self._gateway_request(
                {"model": "bge-reranker-v2-m3", "query": query, "documents": documents}
            )
            headers = {**headers, **gateway_correlation_headers()}
            response = self._http.post(f"{self.gateway_url}/v1/rerank", content=body, headers=headers)
        except httpx.HTTPError as error:
            raise RuntimeError("Reranker gateway is unreachable") from error
        try:
            if response.status_code != 200:
                # The status and the "refused before dispatch" marker travel
                # by attribute name (``with_gateway_status``): the dispatcher
                # waits out a cold model on a 502/503/504 and a busy one on a
                # marked 429.
                raise with_gateway_status(
                    RuntimeError(f"Reranker gateway request failed with status {response.status_code}"),
                    response.status_code,
                    not_dispatched=refusal_before_dispatch(response.status_code, response.headers) is not None,
                )
            payload = response.json()
            if isinstance(payload, list):
                data = payload
            elif isinstance(payload, dict):
                data = payload.get("data") or payload.get("results")
            else:
                raise ValueError("missing rerank results")
            return RerankerScoreResult(_checked_scores(data, len(documents)), _revision(payload))
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError("Reranker gateway response is invalid") from error
        finally:
            if response is not None:
                response.close()


class _GroupedRefused(Exception):
    """The grouped request was refused as a request; fall back to one per group."""


def _checked_scores(data: object, count: int) -> tuple[float, ...]:
    """Validate one rerank result list (indexes 0..count-1, finite scores) in index order."""

    if not isinstance(data, list):
        raise ValueError("missing rerank results")
    if not all(isinstance(item, dict) and type(item.get("index")) is int for item in data):
        raise ValueError("invalid rerank indexes")
    indexed = sorted(data, key=lambda item: item["index"])
    indexes = [item["index"] for item in indexed]
    scores = [item.get("relevance_score", item.get("score")) for item in indexed]
    try:
        finite_scores = [math.isfinite(float(score)) for score in scores]
    except (TypeError, ValueError, OverflowError):
        finite_scores = []
    if (
        indexes != list(range(count))
        or len(scores) != count
        or any(not isinstance(score, (int, float)) or isinstance(score, bool) for score in scores)
        or len(finite_scores) != len(scores) or not all(finite_scores)
    ):
        raise ValueError("unexpected reranker score count")
    return tuple(float(score) for score in scores)


def _revision(payload: object) -> str | None:
    revision = payload.get("model_revision") if isinstance(payload, dict) else None
    if isinstance(revision, str) and len(revision) == 40 and all(char in "0123456789abcdef" for char in revision):
        return revision
    return None
