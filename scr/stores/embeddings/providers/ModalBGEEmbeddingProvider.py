"""Application-side BGE client that communicates only with the model gateway."""

from __future__ import annotations

from dataclasses import replace as dataclass_replace
import json
import math
import os

import httpx

from scr.model_gateway_settings import ModelGatewaySettings
from scr.observability import current_correlation_context, outbound_trace_headers
from scr.shared.service_auth import (
    ServiceAuthConfigurationError,
    ServiceAuthError,
    ServiceAuthSettings,
    ServicePurpose,
    legacy_development_mode_enabled,
    sign_service_request,
)

from ..EmbeddingInterface import EmbeddingInterface
from scr.stores.embeddings.gateway_admission import (
    GatewayRefusedBeforeDispatch,
    refusal_before_dispatch,
    with_gateway_status,
)
from scr.stores.embeddings.batching import (
    DEFAULT_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
    EMBEDDING_CONNECT_TIMEOUT_SECONDS,
    EMBEDDING_POOL_TIMEOUT_SECONDS,
    EmbeddingBatchInvalid,
    EmbeddingItem,
    EmbeddingResultMismatch,
    dense_gateway_ceilings,
    embed_batched,
    plan_embedding_batches,
)

EMBEDDING_MODEL = "bge-m3"


#: Ambient ids, in order of preference, that become the gateway hop's ``X-Request-ID``.
_REQUEST_ID_SOURCES = ("request_id", "run_id", "job_id")


def gateway_correlation_headers() -> dict[str, str]:
    """``traceparent`` plus ``X-Request-ID`` from the ambient request (plan 2026-11-10).

    Both are unsigned correlation metadata added after the service signature,
    like the trace header always was; the id is the caller's own opaque
    request/run/job id (already validated by the observability context), so
    the gateway and the GPU server log the same id instead of a random one.
    """

    headers = dict(outbound_trace_headers())
    ambient = current_correlation_context()
    for key in _REQUEST_ID_SOURCES:
        value = ambient.get(key)
        if value:
            headers["X-Request-ID"] = value
            break
    return headers


def embedding_request_bytes(texts: list[str]) -> bytes:
    """The exact compact UTF-8 body this client signs for ``texts``.

    Published here, next to the only code that builds it, so a batch planner
    measures the real signed bytes instead of estimating them.  For Arabic an
    estimate is wrong by a large factor.
    """

    return json.dumps(
        {"model": EMBEDDING_MODEL, "input": texts},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


class BGEProviderUnavailable(RuntimeError):
    """The signed BGE gateway or its upstream is temporarily unavailable."""


class BGEProviderResponseError(RuntimeError):
    """The gateway returned an invalid embedding response."""


class BGEProviderNotDispatched(BGEProviderUnavailable, GatewayRefusedBeforeDispatch):
    """A ``429``/``503`` the gateway marked ``not-dispatched``: safe to requeue.

    Still a ``BGEProviderUnavailable``, so every existing handler keeps working;
    a caller that can wait (the ingestion worker) catches it first and honours
    ``retry_after_seconds``.
    """


class ModalBGEEmbeddingProvider(EmbeddingInterface):
    """Delegates embeddings to the authenticated gateway, never to Modal.

    This client publishes its own batch contract -- its ceilings, its exact
    signed body size, which failures are worth retrying a portion of a batch
    for, and the two refusal types -- so a caller batches through the provider
    it already depends on and never has to reach into the batching module
    itself.  Every value in that contract derives from the one declared ceiling
    in ``scr.stores.embeddings.batching``; none is declared here.
    """

    #: Raised when no single gateway request may carry a text or a batch.
    BatchRefused = EmbeddingBatchInvalid
    #: Raised when the provider's own results did not cover the batch.
    ResultMismatch = EmbeddingResultMismatch
    #: Transient failures for which retrying only the failed portion is right.
    #: A ledger refusal is deliberately absent: an exhausted paid budget must
    #: stop the work, never be retried into more spend.
    RETRYABLE_FAILURES: tuple[type[BaseException], ...] = (
        BGEProviderUnavailable,
        BGEProviderResponseError,
    )

    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        service_auth_settings: ServiceAuthSettings | None = None,
        gateway_url: str | None = None,
        timeout_seconds: float = DEFAULT_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
    ):
        self.gateway_url = (gateway_url if gateway_url is not None else ModelGatewaySettings.from_environment().url).strip().rstrip("/")
        self.gateway_api_key = os.getenv("MODEL_GATEWAY_API_KEY", "").strip()
        self._owns_http_client = http_client is None
        self._service_auth_settings = service_auth_settings
        # The deadline is declared beside the batch ceilings it feeds, so the
        # batch this client admits and the time it allows itself can never
        # disagree.  A shorter deadline yields smaller batches, by construction.
        self._timeout_seconds = float(timeout_seconds)
        self._http = http_client or httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(
                self._timeout_seconds,
                connect=EMBEDDING_CONNECT_TIMEOUT_SECONDS,
                pool=EMBEDDING_POOL_TIMEOUT_SECONDS,
            ),
        )

    def _validate_gateway(self) -> None:
        try:
            url = httpx.URL(self.gateway_url)
        except httpx.InvalidURL:
            raise BGEProviderUnavailable("MODEL_GATEWAY_URL is invalid") from None
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
            raise BGEProviderUnavailable("MODEL_GATEWAY_URL must be an HTTP(S) base URL without credentials, query or fragment")

    def validate_configuration(self) -> None:
        """Validate the signed Gateway boundary without sending model input."""

        self._validate_gateway()
        # Build and sign a minimal body locally.  This catches a missing site,
        # keyring, replay configuration, or invalid transport policy before a
        # library route is exposed, without contacting Gateway or Modal.
        self._gateway_request({"model": "bge-m3", "input": ["configured"]})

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
                raise BGEProviderUnavailable("RAVEN_CHAT_SITE is required for signed BGE gateway requests")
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
                    transport_url=f"{self.gateway_url}/v1/embeddings",
                    body=body,
                    owner_user_id=None,
                    channel_id=None,
                    key_id=key_id,
                )
            except (ServiceAuthConfigurationError, ServiceAuthError) as error:
                raise BGEProviderUnavailable("BGE gateway signing is unavailable") from error
        if not legacy_development_mode_enabled():
            raise BGEProviderUnavailable("BGE gateway service authentication is not configured")
        if not self.gateway_api_key or any(character in self.gateway_api_key for character in "\r\n"):
            raise BGEProviderUnavailable("MODEL_GATEWAY_API_KEY is required in development mode")
        return body, {"Authorization": f"Bearer {self.gateway_api_key}", "content-type": "application/json"}

    def embed_query(self, text: str) -> list[float]:
        if not text.strip():
            raise ValueError("Cannot embed an empty query")
        return self.embed_texts([text])[0]

    def assert_within_batch_ceilings(self, texts: list[str]) -> None:
        """Refuse a batch no single gateway request may carry, before paying.

        Delegates to the one declared ceiling, so count, per-text tokens,
        whole-batch tokens, request bytes and the deadline are all checked here
        by exactly the code that plans batches elsewhere.  A caller that packed
        with ``dense_gateway_ceilings`` always passes; one that did not is
        refused before the reservation is taken, so an over-sized batch cannot
        spend a ledger unit on a request the gateway would reject.
        """

        plan = plan_embedding_batches(
            [EmbeddingItem(f"{index}", text) for index, text in enumerate(texts)],
            ceilings=self.batch_ceilings(),
            body_bytes=self.request_body_size,
        )
        if len(plan) != 1:
            raise EmbeddingBatchInvalid(
                "embedding batch exceeds one gateway request; pack it first"
            )

    def batch_ceilings(self):
        """This client's ceilings, including its own request deadline."""

        return dense_gateway_ceilings(request_timeout_seconds=self._timeout_seconds)

    @staticmethod
    def request_body_bytes(texts) -> bytes:
        """The exact compact UTF-8 body this client signs for ``texts``."""

        return embedding_request_bytes(list(texts))

    @classmethod
    def request_body_size(cls, texts) -> int:
        """Exact signed body size for ``texts``, measured and never estimated."""

        return len(cls.request_body_bytes(texts))

    @classmethod
    def plan_batches(cls, texts, *, ceilings=None, max_items=None, max_body_bytes=None):
        """Pack ``texts`` into the largest batches this route admits.

        Returns lists of texts, for callers that only need the widths.  Raises
        ``BatchRefused`` for a text no single request could carry.
        """

        resolved = ceilings if ceilings is not None else dense_gateway_ceilings()
        overrides: dict[str, object] = {}
        if max_items is not None:
            overrides["max_texts"] = max_items
        if max_body_bytes is not None:
            overrides["max_request_bytes"] = max_body_bytes
        if overrides:
            resolved = dataclass_replace(resolved, **overrides)
        plan = plan_embedding_batches(
            [EmbeddingItem(f"{index}", text) for index, text in enumerate(texts)],
            ceilings=resolved,
            body_bytes=cls.request_body_size,
        )
        return [[item.text for item in batch] for batch in plan]

    @classmethod
    def batched_by_identifier(
        cls,
        texts_by_identifier,
        *,
        dispatch,
        ceilings=None,
        on_dispatch=None,
    ) -> dict[str, list[float]]:
        """Embed a mapping of identifier to text, keyed back by identifier.

        The identifier -- not the position -- carries the pairing, so batching,
        a reordered plan and a bisected retry can never move one chunk's
        vector onto another chunk's text.

        ``dispatch`` is required and receives plain texts, because the caller
        owns the send.  The durable worker wraps this client in a pacing proxy
        that must stay in the call path on every batch, including every retried
        half, and a caller's test double only has to be able to embed texts.
        On failure only the failed portion is retried, bisected, so a wider
        batch does not cost more per document when one item is bad.

        A classmethod on purpose: the batch contract belongs to this gateway
        route, not to one instance, so a caller holding a wrapper around the
        provider can still batch exactly the way this client would.
        """

        items = [
            EmbeddingItem(identifier, text)
            for identifier, text in texts_by_identifier.items()
        ]
        return embed_batched(
            items,
            ceilings=ceilings if ceilings is not None else dense_gateway_ceilings(),
            body_bytes=cls.request_body_size,
            # The caller's hook sees plain texts, so nothing outside this
            # module needs to know how a batch is represented.
            dispatch=lambda batch: dispatch([item.text for item in batch]),
            retry_on=cls.RETRYABLE_FAILURES,
            on_dispatch=(lambda _batch: on_dispatch()) if on_dispatch is not None else None,
        )

    def embed_identified(self, texts_by_identifier, *, on_dispatch=None) -> dict[str, list[float]]:
        """``batched_by_identifier`` sending through this instance."""

        return self.batched_by_identifier(
            texts_by_identifier,
            dispatch=self.embed_texts,
            ceilings=self.batch_ceilings(),
            on_dispatch=on_dispatch,
        )

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        self._validate_gateway()
        self.assert_within_batch_ceilings(texts)
        return self._embed_texts_request(texts)

    def _embed_texts_request(self, texts: list[str]) -> list[list[float]]:
        try:
            body, headers = self._gateway_request({"model": "bge-m3", "input": texts})
            # Correlation metadata is added only after the signed service
            # envelope is complete. It is never an authorization component.
            headers = {**headers, **gateway_correlation_headers()}
            response = self._http.post(f"{self.gateway_url}/v1/embeddings", content=body, headers=headers)
        except httpx.HTTPError as error:
            raise BGEProviderUnavailable("BGE gateway is unreachable") from error
        try:
            if response.status_code != 200:
                refusal = refusal_before_dispatch(response.status_code, response.headers)
                if refusal is not None:
                    raise with_gateway_status(BGEProviderNotDispatched(
                        f"BGE gateway refused before dispatch with status {response.status_code}",
                        status_code=refusal[0],
                        retry_after_seconds=refusal[1],
                    ), response.status_code, not_dispatched=True)
                raise with_gateway_status(
                    BGEProviderUnavailable(f"BGE gateway request failed with status {response.status_code}"),
                    response.status_code,
                )
            data = response.json()["data"]
            if not isinstance(data, list):
                raise ValueError("missing embedding data")
            indexed = sorted(data, key=lambda item: item["index"])
            indexes = [item["index"] for item in indexed]
            vectors = [item["embedding"] for item in indexed]
            if (
                indexes != list(range(len(texts)))
                or len(vectors) != len(texts)
                or any(
                    not isinstance(vector, list)
                    or not vector
                    or any(not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)) for value in vector)
                    for vector in vectors
                )
            ):
                raise ValueError("unexpected embedding count")
            return [[float(value) for value in vector] for vector in vectors]
        except (KeyError, TypeError, ValueError) as error:
            raise BGEProviderResponseError("BGE gateway response is invalid") from error
        finally:
            response.close()
