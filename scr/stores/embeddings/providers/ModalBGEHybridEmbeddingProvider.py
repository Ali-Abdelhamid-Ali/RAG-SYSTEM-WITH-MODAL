"""Retired generation-gateway hybrid dispatch; use LocalRetrievalClient.
Pure batch planning and embedding value types remain import compatible."""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from numbers import Integral, Real

import httpx

from scr.model_cost_ledger import paid_call_guard
from scr.shared.service_auth import (
    ServiceAuthSettings,
)
from scr.stores.embeddings.batching import (
    MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
    EmbeddingBatchInvalid,
    EmbeddingItem,
    EmbeddingResultMismatch,
    embed_batched,
    hybrid_gateway_ceilings,
    plan_embedding_batches,
)
from scr.stores.embeddings.gateway_admission import (
    GatewayRefusedBeforeDispatch,
)

HYBRID_MODEL = "bge-m3-hybrid-v1"
HYBRID_DIMENSION = 1024

# Every bound below is derived from the one declared ceiling in
# ``scr.stores.embeddings.batching``; none is re-declared here.  The hybrid
# route's count and byte limits are whichever of the application ceiling and
# the hybrid route's declared limits is smaller.
_HYBRID_CEILINGS = hybrid_gateway_ceilings()
MAX_HYBRID_INPUTS = _HYBRID_CEILINGS.max_texts
MAX_HYBRID_REQUEST_BYTES = _HYBRID_CEILINGS.max_request_bytes
MAX_HYBRID_TIMEOUT_SECONDS = MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS


class HybridEmbeddingUnavailable(RuntimeError):
    """The authenticated hybrid service is temporarily unavailable."""


class HybridEmbeddingResponseError(RuntimeError):
    """The hybrid service returned a response outside the strict contract."""


class HybridEmbeddingNotDispatched(HybridEmbeddingUnavailable, GatewayRefusedBeforeDispatch):
    """A ``429``/``503`` the gateway marked ``not-dispatched``: safe to requeue."""


@dataclass(frozen=True, slots=True)
class HybridEmbedding:
    """One validated dense vector and optional lexical sparse vector."""

    dense: tuple[float, ...]
    sparse_indices: tuple[int, ...]
    sparse_values: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class HybridEmbeddingResult:
    """Validated vectors and revision from one response, never shared state."""

    embeddings: tuple[HybridEmbedding, ...]
    model_revision: str | None


def hybrid_embedding_request_bytes(texts) -> bytes:
    """The exact compact UTF-8 body this client signs for ``texts``."""

    return json.dumps(
        {"model": HYBRID_MODEL, "input": list(texts)},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


class ModalBGEHybridEmbeddingProvider:
    """Call only the signed Gateway; direct Modal access is deliberately absent.

    Like the dense client, this publishes its own batch contract so callers
    batch through the provider rather than reaching into the batching module.
    Every bound derives from the one declared ceiling, and the hybrid route's
    count and character limits are the deployed service's own, which are
    smaller than the application's.
    """

    #: Raised when no single hybrid request may carry a text or a batch.
    BatchRefused = EmbeddingBatchInvalid
    #: Raised when the provider's own results did not cover the batch.
    ResultMismatch = EmbeddingResultMismatch
    #: Transient failures worth retrying only the failed portion of a batch
    #: for.  A ledger refusal is deliberately absent.
    RETRYABLE_FAILURES: tuple[type[BaseException], ...] = (
        HybridEmbeddingUnavailable,
        HybridEmbeddingResponseError,
    )

    @staticmethod
    def request_body_bytes(texts) -> bytes:
        """The exact compact UTF-8 body this client signs for ``texts``."""

        return hybrid_embedding_request_bytes(texts)

    @classmethod
    def request_body_size(cls, texts) -> int:
        """Exact signed body size for ``texts``, measured and never estimated."""

        return len(cls.request_body_bytes(texts))

    @classmethod
    def batch_ceilings(cls, *, timeout_seconds: float = MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS):
        """This route's ceilings at a given request deadline."""

        return hybrid_gateway_ceilings(request_timeout_seconds=timeout_seconds)

    @classmethod
    def plan_batches(cls, texts, *, ceilings=None, timeout_seconds: float = MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS):
        """Pack ``texts`` into the largest batches this route admits."""

        plan = plan_embedding_batches(
            [EmbeddingItem(f"{index}", text) for index, text in enumerate(texts)],
            ceilings=ceilings if ceilings is not None else cls.batch_ceilings(timeout_seconds=timeout_seconds),
            body_bytes=cls.request_body_size,
        )
        return [[item.text for item in batch] for batch in plan]

    @classmethod
    def batched_by_identifier(
        cls,
        texts_by_identifier,
        *,
        dispatch,
        timeout_seconds: float = MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
        ceilings=None,
        on_dispatch=None,
    ) -> dict[str, object]:
        """Embed a mapping of identifier to text, keyed back by identifier.

        See the dense client: the identifier carries the pairing, the caller
        owns the send so a pacing proxy stays in the call path, and only the
        failed portion of a batch is ever retried.
        """

        items = [
            EmbeddingItem(identifier, text)
            for identifier, text in texts_by_identifier.items()
        ]
        return embed_batched(
            items,
            ceilings=ceilings if ceilings is not None else cls.batch_ceilings(timeout_seconds=timeout_seconds),
            body_bytes=cls.request_body_size,
            dispatch=lambda batch: dispatch([item.text for item in batch]),
            retry_on=cls.RETRYABLE_FAILURES,
            on_dispatch=(lambda _batch: on_dispatch()) if on_dispatch is not None else None,
        )

    def embed_identified(
        self,
        texts_by_identifier,
        *,
        timeout_seconds: float = MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
        on_dispatch=None,
    ) -> dict[str, object]:
        """``batched_by_identifier`` sending through this instance."""

        return self.batched_by_identifier(
            texts_by_identifier,
            dispatch=lambda texts: self.embed_texts(texts, timeout_seconds=timeout_seconds),
            timeout_seconds=timeout_seconds,
            on_dispatch=on_dispatch,
        )

    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        service_auth_settings: ServiceAuthSettings | None = None,
        gateway_url: str | None = None,
    ) -> None:
        self.gateway_url = (gateway_url if gateway_url is not None else os.getenv("MODEL_GATEWAY_URL", "")).strip().rstrip("/")
        self.gateway_api_key = os.getenv("MODEL_GATEWAY_API_KEY", "").strip()
        self._owns_http_client = http_client is None
        self._service_auth_settings = service_auth_settings
        self._http = http_client or httpx.Client(
            follow_redirects=False, timeout=httpx.Timeout(120, connect=10, pool=5)
        )

    def validate_configuration(self) -> None:
        """Validate local signed transport configuration without an inference."""

        self._validate_gateway()
        self._gateway_request({"model": HYBRID_MODEL, "input": ["configured"]})

    def close(self) -> None:
        if self._owns_http_client:
            self._http.close()

    def _validate_gateway(self) -> None:
        try:
            url = httpx.URL(self.gateway_url)
        except httpx.InvalidURL:
            raise HybridEmbeddingUnavailable("MODEL_GATEWAY_URL is invalid") from None
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
            raise HybridEmbeddingUnavailable("MODEL_GATEWAY_URL must be an HTTP(S) base URL without credentials, query or fragment")

    def _gateway_request(self, payload: dict[str, object]) -> tuple[bytes, dict[str, str]]:
        del payload  # Legacy inputs never reach an I/O boundary.
        raise HybridEmbeddingUnavailable("legacy_retrieval_gateway_retired: use_LocalRetrievalClient")

    def embed_texts(self, texts: list[str], *, timeout_seconds: float = 120) -> list[HybridEmbedding]:
        return list(self.embed_texts_with_provenance(texts, timeout_seconds=timeout_seconds).embeddings)

    def embed_texts_with_provenance(
        self, texts: list[str], *, timeout_seconds: float = 120,
    ) -> HybridEmbeddingResult:
        """Expose the same validated response without another request.

        Existing pinned-revision rejection remains mandatory. Empty batches
        make no request, so they carry no asserted provider revision.
        """
        if not texts:
            return HybridEmbeddingResult((), None)
        if (
            not 1 <= len(texts) <= MAX_HYBRID_INPUTS
            or any(not isinstance(text, str) or not text.strip() for text in texts)
            or not isinstance(timeout_seconds, (int, float))
            or isinstance(timeout_seconds, bool)
            or not 1 <= float(timeout_seconds) <= MAX_HYBRID_TIMEOUT_SECONDS
        ):
            raise ValueError("hybrid embedding text is invalid")
        self._validate_gateway()
        # Reserve before the paid dispatch and settle after it. With a
        # configured ledger that is exhausted, expired or invalid, this refuses
        # with a typed ``PaidCallRefused`` and no request is ever built or
        # sent; with no ledger configured (M4.12) the call runs unmetered and
        # is only counted.
        with paid_call_guard("embedding", site="hybrid_embedding"):
            return self._hybrid_request_within_budget(texts, timeout_seconds=timeout_seconds)

    def _hybrid_request_within_budget(
        self, texts: list[str], *, timeout_seconds: float,
    ) -> HybridEmbeddingResult:
        del texts, timeout_seconds  # Legacy inputs never reach an I/O boundary.
        raise HybridEmbeddingUnavailable("legacy_retrieval_gateway_retired: use_LocalRetrievalClient")

    @staticmethod
    def _entry(raw: object) -> HybridEmbedding:
        if not isinstance(raw, dict):
            raise ValueError("hybrid response item is invalid")
        dense = raw.get("embedding")
        if (
            not isinstance(dense, list)
            or len(dense) != HYBRID_DIMENSION
            or any(not isinstance(value, Real) or isinstance(value, bool) or not math.isfinite(float(value)) for value in dense)
        ):
            raise ValueError("hybrid dense vector is invalid")
        sparse = raw.get("sparse_embedding")
        if sparse is None:
            return HybridEmbedding(tuple(float(value) for value in dense), (), ())
        if not isinstance(sparse, dict):
            raise ValueError("hybrid sparse vector is invalid")
        indices, values = sparse.get("indices"), sparse.get("values")
        if (
            not isinstance(indices, list)
            or not isinstance(values, list)
            or not indices
            or len(indices) != len(values)
        ):
            raise ValueError("hybrid sparse vector is invalid")
        converted_indices: list[int] = []
        converted_values: list[float] = []
        for index, value in zip(indices, values, strict=True):
            if (
                not isinstance(index, Integral)
                or isinstance(index, bool)
                or not 0 <= int(index) <= 2**32 - 1
                or not isinstance(value, Real)
                or isinstance(value, bool)
                or not math.isfinite(float(value))
                or float(value) < 0
            ):
                raise ValueError("hybrid sparse vector is invalid")
            converted_indices.append(int(index))
            converted_values.append(float(value))
        if converted_indices != sorted(converted_indices) or len(set(converted_indices)) != len(converted_indices):
            raise ValueError("hybrid sparse indexes are invalid")
        return HybridEmbedding(tuple(float(value) for value in dense), tuple(converted_indices), tuple(converted_values))
