"""Retrieval-side library search over the index the library worker writes.

The writer owns the index.  ``scr/stores/library/pipeline.py`` (the ``library``
slice) extracts, embeds and writes points, and ``qdrant.py``/``hybrid_qdrant.py``
(also ``library``) own the physical collections, their provisioning and their
payload contract.  This module is the read side (the ``retrieval`` slice): it
embeds one query and reads only SQL-authorized, leased versions through the read
ports the library publishes (``LibraryDenseIndexReader``,
``LibraryHybridIndexReader``).  It never provisions, writes or deletes, and the
library never imports it.

The readiness checks below are the API's non-mutating startup probe: they call
the store's ``verify_ready`` (never ``provision``), so the API still cannot
create a collection; only the worker does.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from math import ceil
from time import monotonic, perf_counter, sleep
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping, Protocol, Sequence, get_args
from uuid import UUID

import httpx
from qdrant_client.http.exceptions import ApiException, ResponseHandlingException

from scr.observability import log_metric

from .contracts import LibraryConflict
from .hybrid_qdrant import (
    HYBRID_INDEX_PROFILE,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridFusedSearchHit,
    LibraryHybridIndexReader,
    fuse_global_rrf,
    fuse_global_weighted,
)
from .pipeline import HYBRID_EMBEDDING_MODEL, dense_point_provenance
from .qdrant import (
    LibraryDenseIndexReader,
    LibrarySearchHit,
    SEARCH_PROFILE_LIVE,
    SEARCH_PROFILE_RECALL,
    STUDENT_COLLECTION,
    UNIVERSITY_COLLECTION,
)

if TYPE_CHECKING:
    from .management import LibrarySearchCandidate


class DenseQueryEmbedder(Protocol):
    """What dense search needs from the embedding gateway client.

    ``ModalBGEEmbeddingProvider`` satisfies it.  Search depends on the
    operations, not on the provider class, so the read side does not import
    the gateway client tree.
    """

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...

    def validate_configuration(self) -> None: ...

    def close(self) -> None: ...


HybridFusion = Literal["weighted", "rrf"]
HYBRID_FUSION_ENV = "RAVEN_LIBRARY_HYBRID_FUSION"
HYBRID_DENSE_WEIGHT_ENV = "RAVEN_LIBRARY_HYBRID_DENSE_WEIGHT"
HYBRID_SPARSE_WEIGHT_ENV = "RAVEN_LIBRARY_HYBRID_SPARSE_WEIGHT"


@dataclass(frozen=True, slots=True)
class HybridFusionSettings:
    """How the dense and sparse rankings of one query are combined (2026-11-05).

    ``weighted`` (default) is the BGE-M3 paper's score sum with its
    MIRACL/MKQA weights ``w_dense=1.0, w_sparse=0.3`` (M3-Embedding, Chen et
    al. 2024, Sec. 4.1): lexical matching is weak across languages, so it
    must not out-vote the multilingual dense score.  ``rrf`` keeps the
    previous equal-vote reciprocal-rank fusion (k=2).
    """

    fusion: HybridFusion = "weighted"
    dense_weight: float = 1.0
    sparse_weight: float = 0.3

    def __post_init__(self) -> None:
        if self.fusion not in get_args(HybridFusion):
            raise ValueError(f"{HYBRID_FUSION_ENV} must be weighted or rrf")
        for name, value in ((HYBRID_DENSE_WEIGHT_ENV, self.dense_weight), (HYBRID_SPARSE_WEIGHT_ENV, self.sparse_weight)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= float(value) <= 10:
                raise ValueError(f"{name} must be a number from 0 to 10")
        if self.dense_weight + self.sparse_weight <= 0:
            raise ValueError("the hybrid fusion weights must not both be 0")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "HybridFusionSettings":
        env = os.environ if environ is None else environ
        defaults = cls()
        fusion = (env.get(HYBRID_FUSION_ENV) or "").strip().lower() or defaults.fusion

        def weight(name: str, default: float) -> float:
            raw = (env.get(name) or "").strip()
            try:
                return float(raw) if raw else default
            except ValueError:
                raise ValueError(f"{name} must be a number") from None

        return cls(
            fusion=fusion,  # type: ignore[arg-type]  -- validated in __post_init__
            dense_weight=weight(HYBRID_DENSE_WEIGHT_ENV, defaults.dense_weight),
            sparse_weight=weight(HYBRID_SPARSE_WEIGHT_ENV, defaults.sparse_weight),
        )


class HybridQueryEmbedder(Protocol):
    """What hybrid search needs from the hybrid embedding gateway client.

    ``ModalBGEHybridEmbeddingProvider`` satisfies it.  An optional
    ``embed_texts_with_provenance`` is looked up by name for same-request
    provenance capture, exactly as before the split.
    """

    def embed_texts(self, texts: list[str], *, timeout_seconds: float = 120) -> Sequence[Any]: ...

    def validate_configuration(self) -> None: ...

    def close(self) -> None: ...


SEARCH_DEADLINE_SECONDS = 120
DEFAULT_SEARCH_EMBEDDING_TIMEOUT_SECONDS = 90

#: The two search sweep widths a retrieval caller may choose between.  A
#: student-facing request takes ``live``; the offline evaluation harness takes
#: ``recall``, because an evaluation that under-reports recall because of a
#: latency-tuned sweep is weaker evidence than the tuning claims.
#:
#: This is a per-call argument and not a per-call-site constant, because the
#: Qdrant call sites below are *shared*: ``compose_native_library_context`` in
#: ``scr/integrations/raven_job_service.py`` builds the one dense/hybrid
#: pipeline pair that both the student chat job runner and
#: ``scr/stores/library/evaluation_entrypoint.py`` consume.  Pinning any site
#: to ``recall`` would therefore widen every student search as well, which is
#: the opposite of the intent.  ``neighbor`` is deliberately not offered here:
#: adjacent-chunk expansion is searched exactly and resolves its own profile
#: inside the store.
SEARCH_PROFILES = (SEARCH_PROFILE_LIVE, SEARCH_PROFILE_RECALL)


def _validated_search_profile(search_profile: str) -> str:
    """Refuse an unknown profile before any embedding or Qdrant call runs."""

    if search_profile not in SEARCH_PROFILES:
        raise LibraryConflict("library search profile is invalid")
    return search_profile


@dataclass(frozen=True, slots=True)
class LibrarySearchExecution:
    """One bounded dense-search execution and its already-computed query vector.

    The vector is ephemeral request state.  It is never persisted, surfaced
    through HTTP, or copied into retrieval provenance.  A post-processor may
    reuse it for a strictly authorized adjacent-point query rather than paying
    for another embedding or inventing neighbor similarity scores.
    """

    hits: tuple[LibrarySearchHit, ...]
    query_vector: tuple[float, ...]
    #: Points this search read that predate dense provenance stamping (see
    #: ``dense_point_provenance``).  Non-zero means the selected versions still
    #: need a re-index; it never changes the hits.
    unstamped_points: int = 0


@dataclass(frozen=True, slots=True)
class HybridLibrarySearchExecution:
    """Ephemeral hybrid query vectors and globally fused ordering results."""

    fused_hits: tuple[HybridFusedSearchHit, ...]
    dense_query_vector: tuple[float, ...]
    sparse_indices: tuple[int, ...]
    sparse_values: tuple[float, ...]
    # Present only for an opt-in same-request capture. Normal search keeps no
    # extra model provenance state.
    embedding_revision: str | None = None

    @property
    def hits(self) -> tuple[HybridFusedSearchHit, ...]:
        """Compatibility accessor; consumers should name fused ordering explicitly."""

        return self.fused_hits


def build_library_search_embedding_http_client(*, deadline_seconds: float = SEARCH_DEADLINE_SECONDS) -> httpx.Client:
    """Build the interactive query transport within the total search deadline.

    Ingestion has a separate 660-second cold-start budget.  Search gets one
    BGE call plus Qdrant work inside its 120-second whole-request deadline, so
    its transport must be materially shorter and cannot borrow the worker
    client configuration.
    """

    if (
        not isinstance(deadline_seconds, (int, float))
        or isinstance(deadline_seconds, bool)
        or not 11 <= float(deadline_seconds) <= SEARCH_DEADLINE_SECONDS
    ):
        raise RuntimeError("library search deadline must be 11..120 seconds")
    # Preserve at least ten seconds for local, authorization-filtered Qdrant
    # reads after the single signed embedding request.  The query-only profile
    # provides a 60-second whole retrieval budget; it therefore cannot borrow
    # the worker's cold-indexing timeout.
    maximum_embedding_timeout = float(deadline_seconds) - 10
    raw = os.getenv(
        "RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS",
        str(DEFAULT_SEARCH_EMBEDDING_TIMEOUT_SECONDS),
    )
    try:
        timeout_seconds = float(raw)
    except ValueError as error:
        raise RuntimeError("RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS is invalid") from error
    if not 1 <= timeout_seconds <= maximum_embedding_timeout:
        raise RuntimeError(
            "RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS must leave ten seconds for Qdrant"
        )
    return httpx.Client(
        follow_redirects=False,
        timeout=httpx.Timeout(timeout_seconds, connect=10, pool=5),
    )


def _is_safe_qdrant_read_failure(error: BaseException) -> bool:
    """Return whether repeating this read cannot repeat a mutation.

    Only the query path calls this helper.  Invalid filters, payload proof
    failures, and all application-level library errors remain terminal.  A
    Qdrant 4xx response is likewise a deterministic request problem, whereas
    transport failures and server errors may be safely retried while the SQL
    search lease is still held.
    """

    if isinstance(error, (OSError, httpx.TransportError, ResponseHandlingException)):
        return True
    if isinstance(error, ApiException):
        status = getattr(error, "status", None)
        return isinstance(status, int) and not isinstance(status, bool) and 500 <= status <= 599
    return False


def _safe_qdrant_read(
    operation: Callable[[int], list[object]],
    *,
    started: float,
    deadline_seconds: float,
    timeout_cap_seconds: float,
    safe_retry_count: int,
    retry_backoff_seconds: float,
) -> list[object]:
    """Run one idempotent Qdrant read with a single shared deadline.

    The operation itself gets no more than the remaining wall-clock budget and
    never more than the configured per-read cap.  Backoff is included in that
    same budget, so retries cannot stack new work behind an expired request.
    """

    for attempt in range(safe_retry_count + 1):
        remaining = deadline_seconds - (monotonic() - started)
        if remaining <= 0:
            raise LibraryConflict("library search deadline exceeded")
        timeout_seconds = max(1, min(int(timeout_cap_seconds), ceil(remaining)))
        try:
            return operation(timeout_seconds)
        except Exception as error:
            if not _is_safe_qdrant_read_failure(error) or attempt >= safe_retry_count:
                raise
            remaining = deadline_seconds - (monotonic() - started)
            delay = min(retry_backoff_seconds * (2**attempt), remaining)
            if delay <= 0:
                raise LibraryConflict("library search deadline exceeded") from error
            sleep(delay)
    raise AssertionError("unreachable safe Qdrant retry loop")


class LibraryPipelineReadiness:
    """Non-mutating isolated-library dependency check used by API startup."""

    def __init__(self, *, qdrant: LibraryDenseIndexReader, embedder: DenseQueryEmbedder) -> None:
        self._qdrant = qdrant
        self._embedder = embedder

    def check_ready(self) -> None:
        self._qdrant.verify_ready()
        self._embedder.validate_configuration()

    def close(self) -> None:
        self._embedder.close()
        self._qdrant.close()


class HybridLibraryPipelineReadiness:
    """Non-mutating dependency check for an explicitly enabled hybrid profile."""

    def __init__(self, *, qdrant: LibraryHybridIndexReader, embedder: HybridQueryEmbedder) -> None:
        self._qdrant = qdrant
        self._embedder = embedder

    def check_ready(self) -> None:
        self._qdrant.verify_ready()
        self._embedder.validate_configuration()

    def close(self) -> None:
        self._embedder.close()
        self._qdrant.close()


class LibrarySearchPipeline:
    """Query BGE once, then search only SQL-authorized leased versions.

    SQL authorization and lease acquisition/release remain in the API
    management service. This port consumes the opaque candidates while keeping
    one deadline over the whole vector phase, rather than granting every
    selected version an independent cold-provider budget.
    """

    def __init__(
        self,
        *,
        qdrant: LibraryDenseIndexReader,
        embedder: DenseQueryEmbedder,
        qdrant_timeout_seconds: float = SEARCH_DEADLINE_SECONDS,
        safe_retry_count: int = 0,
        safe_retry_backoff_seconds: float = 0.2,
    ) -> None:
        if (
            not isinstance(qdrant_timeout_seconds, (int, float))
            or isinstance(qdrant_timeout_seconds, bool)
            or not 1 <= float(qdrant_timeout_seconds) <= SEARCH_DEADLINE_SECONDS
        ):
            raise ValueError("library Qdrant read timeout must be 1..120 seconds")
        if not isinstance(safe_retry_count, int) or isinstance(safe_retry_count, bool) or not 0 <= safe_retry_count <= 2:
            raise ValueError("library Qdrant safe retry count must be 0..2")
        if (
            not isinstance(safe_retry_backoff_seconds, (int, float))
            or isinstance(safe_retry_backoff_seconds, bool)
            or not 0 < float(safe_retry_backoff_seconds) <= 5
        ):
            raise ValueError("library Qdrant safe retry backoff must be 0..5 seconds")
        self._qdrant = qdrant
        self._embedder = embedder
        self._qdrant_timeout_seconds = float(qdrant_timeout_seconds)
        self._safe_retry_count = safe_retry_count
        self._safe_retry_backoff_seconds = float(safe_retry_backoff_seconds)

    def close(self) -> None:
        """Release worker-independent API search transports at shutdown."""

        self._embedder.close()
        self._qdrant.close()

    def search(
        self,
        *,
        query: str,
        candidates: Sequence["LibrarySearchCandidate"],
        owner_user_id: str,
        deadline_seconds: float = SEARCH_DEADLINE_SECONDS,
        per_version_limit: int = 8,
        limit: int = 20,
        search_profile: str = SEARCH_PROFILE_LIVE,
    ) -> list[LibrarySearchHit]:
        """Return dense hits for existing callers without exposing query state."""

        return list(
            self.search_with_query_vector(
                query=query,
                candidates=candidates,
                owner_user_id=owner_user_id,
                deadline_seconds=deadline_seconds,
                per_version_limit=per_version_limit,
                limit=limit,
                search_profile=search_profile,
            ).hits
        )

    def search_with_query_vector(
        self,
        *,
        query: str,
        candidates: Sequence["LibrarySearchCandidate"],
        owner_user_id: str,
        deadline_seconds: float = SEARCH_DEADLINE_SECONDS,
        per_version_limit: int = 8,
        limit: int = 20,
        search_profile: str = SEARCH_PROFILE_LIVE,
    ) -> LibrarySearchExecution:
        """Search once and retain the bounded vector for immediate post-processing.

        ``search_profile`` selects the Qdrant sweep width: ``live`` for student
        requests, ``recall`` for the offline evaluation harness.  It defaults to
        ``live`` so that no caller silently widens a student-facing search.
        """

        search_profile = _validated_search_profile(search_profile)
        if not isinstance(query, str) or not query.strip():
            raise LibraryConflict("library search query is invalid")
        if not isinstance(owner_user_id, str) or not owner_user_id:
            raise LibraryConflict("library search owner is invalid")
        if not 1 <= deadline_seconds <= SEARCH_DEADLINE_SECONDS:
            raise LibraryConflict("library search deadline is invalid")
        if not 1 <= per_version_limit <= 20 or not 1 <= limit <= 50:
            raise LibraryConflict("library search limit is invalid")
        if not candidates:
            # There is no useful query vector when no authorized version is
            # selected; callers must keep this model-free/no-context path.
            return LibrarySearchExecution((), ())
        if any(candidate.index_profile != "dense-v1" for candidate in candidates):
            raise LibraryConflict("dense search cannot query a non-dense library profile")
        started = monotonic()
        embedding_started = perf_counter()
        log_metric("stage_begin", stage="query_embedding", provider="gateway", model="bge-m3")
        try:
            vectors = self._embedder.embed_texts([query])
        except Exception as error:
            log_metric(
                "stage_failure", stage="query_embedding", outcome="failure", provider="gateway",
                model="bge-m3", duration_ms=max(0, int((perf_counter() - embedding_started) * 1000)),
                error_class=type(error).__name__,
            )
            raise
        log_metric(
            "stage_end", stage="query_embedding", outcome="success", provider="gateway", model="bge-m3",
            duration_ms=max(0, int((perf_counter() - embedding_started) * 1000)), count=1,
        )
        if monotonic() - started > deadline_seconds:
            # The provider transport has its own bounded timeout, but it cannot
            # turn a completed blocking request into a whole-search deadline.
            # Do not issue Qdrant work after an over-budget embedding response.
            raise LibraryConflict("library search deadline exceeded")
        if len(vectors) != 1:
            raise LibraryConflict("library query embedding is invalid")
        query_vector = tuple(vectors[0])
        results: list[LibrarySearchHit] = []
        qdrant_started = perf_counter()
        log_metric("stage_begin", stage="qdrant_query", provider="qdrant", input_candidates=len(candidates))
        try:
            for candidate in candidates:
                remaining = deadline_seconds - (monotonic() - started)
                if remaining <= 0:
                    raise LibraryConflict("library search deadline exceeded")
                if candidate.scope == "private":
                    collection_name, candidate_owner = STUDENT_COLLECTION, owner_user_id
                elif candidate.scope == "public":
                    collection_name, candidate_owner = UNIVERSITY_COLLECTION, None
                else:
                    raise LibraryConflict("library search candidate scope is invalid")
                results.extend(
                    _safe_qdrant_read(
                        lambda timeout_seconds: self._qdrant.search_authorized_version(
                        collection_name=collection_name,
                        version_id=candidate.version_id,
                        course_ref=candidate.course_ref,
                        owner_user_id=candidate_owner,
                        query_vector=query_vector,
                        limit=per_version_limit,
                        timeout_seconds=timeout_seconds,
                        search_profile=search_profile,
                        ),
                        started=started,
                        deadline_seconds=float(deadline_seconds),
                        timeout_cap_seconds=self._qdrant_timeout_seconds,
                        safe_retry_count=self._safe_retry_count,
                        retry_backoff_seconds=self._safe_retry_backoff_seconds,
                    )
                )
        except Exception as error:
            log_metric(
                "stage_failure", stage="qdrant_query", outcome="failure", provider="qdrant",
                duration_ms=max(0, int((perf_counter() - qdrant_started) * 1000)),
                input_candidates=len(candidates), error_class=type(error).__name__,
            )
            raise
        # The final version call may itself consume the remaining allowance.
        # This is a post-I/O guard, not a claim that synchronous HTTP/Qdrant
        # clients can preempt an in-flight operation at an exact wall time.
        if monotonic() - started > deadline_seconds:
            log_metric(
                "stage_failure", stage="qdrant_query", outcome="failure", provider="qdrant",
                duration_ms=max(0, int((perf_counter() - qdrant_started) * 1000)),
                input_candidates=len(candidates), error_class="LibrarySearchDeadlineExceeded",
            )
            raise LibraryConflict("library search deadline exceeded")
        # Provenance is checked on every point Qdrant returned, before ranking:
        # a vector from another model must refuse the search, not be outranked.
        unstamped_points = sum(dense_point_provenance(hit.payload) == "unstamped" for hit in results)
        # Qdrant point IDs are version-scoped. Stable ordering makes the API
        # result deterministic when scores tie across selected versions.
        hits = tuple(sorted(results, key=lambda hit: (-hit.score, str(hit.id)))[:limit])
        log_metric(
            "stage_end", stage="qdrant_query", outcome="success", provider="qdrant",
            duration_ms=max(0, int((perf_counter() - qdrant_started) * 1000)),
            input_candidates=len(candidates), retrieved_candidates=len(hits),
        )
        return LibrarySearchExecution(hits, query_vector, unstamped_points=unstamped_points)


class HybridLibrarySearchPipeline:
    """Search a homogeneous ``hybrid-v1`` candidate set in at most four calls.

    One signed hybrid embedding produces both vectors. Candidates are grouped
    by physical public/private scope, each group uses a server-verified
    version→resource map, and RRF is calculated only after raw rankings from
    every physical collection are assembled globally.
    """

    def __init__(
        self,
        *,
        qdrant: LibraryHybridIndexReader,
        embedder: HybridQueryEmbedder,
        qdrant_timeout_seconds: float = SEARCH_DEADLINE_SECONDS,
        safe_retry_count: int = 0,
        safe_retry_backoff_seconds: float = 0.2,
        fusion: HybridFusionSettings | None = None,
    ) -> None:
        self._fusion = fusion if fusion is not None else HybridFusionSettings()
        if (
            not isinstance(qdrant_timeout_seconds, (int, float))
            or isinstance(qdrant_timeout_seconds, bool)
            or not 1 <= float(qdrant_timeout_seconds) <= SEARCH_DEADLINE_SECONDS
        ):
            raise ValueError("hybrid Qdrant read timeout must be 1..120 seconds")
        if not isinstance(safe_retry_count, int) or isinstance(safe_retry_count, bool) or not 0 <= safe_retry_count <= 2:
            raise ValueError("hybrid Qdrant safe retry count must be 0..2")
        if (
            not isinstance(safe_retry_backoff_seconds, (int, float))
            or isinstance(safe_retry_backoff_seconds, bool)
            or not 0 < float(safe_retry_backoff_seconds) <= 5
        ):
            raise ValueError("hybrid Qdrant safe retry backoff must be 0..5 seconds")
        self._qdrant = qdrant
        self._embedder = embedder
        self._qdrant_timeout_seconds = float(qdrant_timeout_seconds)
        self._safe_retry_count = safe_retry_count
        self._safe_retry_backoff_seconds = float(safe_retry_backoff_seconds)

    def close(self) -> None:
        self._embedder.close()
        self._qdrant.close()

    def search(
        self,
        *,
        query: str,
        candidates: Sequence["LibrarySearchCandidate"],
        owner_user_id: str,
        deadline_seconds: float = SEARCH_DEADLINE_SECONDS,
        per_version_limit: int = 8,
        limit: int = 20,
        search_profile: str = SEARCH_PROFILE_LIVE,
    ) -> list[HybridFusedSearchHit]:
        return list(self.search_with_query_vectors(
            query=query, candidates=candidates, owner_user_id=owner_user_id,
            deadline_seconds=deadline_seconds, per_version_limit=per_version_limit, limit=limit,
            search_profile=search_profile,
        ).hits)

    def search_with_query_vectors(
        self,
        *,
        query: str,
        candidates: Sequence["LibrarySearchCandidate"],
        owner_user_id: str,
        deadline_seconds: float = SEARCH_DEADLINE_SECONDS,
        per_version_limit: int = 8,
        limit: int = 20,
        capture_provenance: bool = False,
        search_profile: str = SEARCH_PROFILE_LIVE,
    ) -> HybridLibrarySearchExecution:
        search_profile = _validated_search_profile(search_profile)
        if not isinstance(query, str) or not query.strip() or not isinstance(owner_user_id, str) or not owner_user_id:
            raise LibraryConflict("hybrid search input is invalid")
        if not isinstance(capture_provenance, bool):
            raise LibraryConflict("hybrid search capture policy is invalid")
        if not 1 <= deadline_seconds <= SEARCH_DEADLINE_SECONDS or not 1 <= per_version_limit <= 20 or not 1 <= limit <= 50:
            raise LibraryConflict("hybrid search limit is invalid")
        if not candidates:
            return HybridLibrarySearchExecution((), (), (), ())
        if any(candidate.index_profile != HYBRID_INDEX_PROFILE for candidate in candidates):
            raise LibraryConflict("hybrid search requires only hybrid library candidates")
        courses = {candidate.course_ref for candidate in candidates}
        if len(courses) != 1 or not next(iter(courses)):
            raise LibraryConflict("hybrid search requires one authorized course")
        course_ref = next(iter(courses))
        grouped: dict[str, dict[UUID, UUID]] = {"public": {}, "private": {}}
        for candidate in candidates:
            if candidate.scope not in grouped:
                raise LibraryConflict("hybrid search candidate scope is invalid")
            if candidate.version_id in grouped[candidate.scope]:
                raise LibraryConflict("hybrid search candidate version is duplicated")
            grouped[candidate.scope][candidate.version_id] = candidate.resource_id
        started = monotonic()
        remaining = deadline_seconds - (monotonic() - started)
        if remaining <= 0:
            raise LibraryConflict("library search deadline exceeded")
        embedding_started = perf_counter()
        log_metric("stage_begin", stage="query_embedding", provider="gateway", model=HYBRID_EMBEDDING_MODEL)
        try:
            provenance_method = getattr(self._embedder, "embed_texts_with_provenance", None)
            result = (
                provenance_method([query], timeout_seconds=min(110, max(1, remaining)))
                if capture_provenance and callable(provenance_method)
                else None
            )
            embedded = list(getattr(result, "embeddings")) if result is not None else self._embedder.embed_texts(
                [query], timeout_seconds=min(110, max(1, remaining)),
            )
            embedding_revision = getattr(result, "model_revision", None) if result is not None else None
        except Exception as error:
            log_metric("stage_failure", stage="query_embedding", outcome="failure", provider="gateway", model=HYBRID_EMBEDDING_MODEL, duration_ms=max(0, int((perf_counter() - embedding_started) * 1000)), error_class=type(error).__name__)
            raise
        log_metric("stage_end", stage="query_embedding", outcome="success", provider="gateway", model=HYBRID_EMBEDDING_MODEL, duration_ms=max(0, int((perf_counter() - embedding_started) * 1000)), count=1)
        if len(embedded) != 1 or monotonic() - started > deadline_seconds:
            raise LibraryConflict("library search deadline exceeded")
        embedding = embedded[0]
        query_limit = min(100, max(limit, per_version_limit))
        dense_hits: list[object] = []
        sparse_hits: list[object] = []
        qdrant_started = perf_counter()
        log_metric("stage_begin", stage="qdrant_query", provider="qdrant", input_candidates=len(candidates))
        try:
            for scope, versions in grouped.items():
                if not versions:
                    continue
                remaining = deadline_seconds - (monotonic() - started)
                if remaining <= 0:
                    raise LibraryConflict("library search deadline exceeded")
                collection = HYBRID_STUDENT_COLLECTION if scope == "private" else HYBRID_UNIVERSITY_COLLECTION
                owner = owner_user_id if scope == "private" else None
                dense_hits.extend(_safe_qdrant_read(
                    lambda timeout_seconds: self._qdrant.search_authorized_versions(
                        collection_name=collection, vector_name="dense", authorized_versions=versions,
                        course_ref=course_ref, owner_user_id=owner, dense_query=embedding.dense,
                        limit=query_limit, timeout_seconds=timeout_seconds,
                        search_profile=search_profile,
                    ),
                    started=started,
                    deadline_seconds=float(deadline_seconds),
                    timeout_cap_seconds=self._qdrant_timeout_seconds,
                    safe_retry_count=self._safe_retry_count,
                    retry_backoff_seconds=self._safe_retry_backoff_seconds,
                ))
                # A punctuation-only query may validly yield no lexical terms;
                # retain a truthful dense-only ordering instead of fabricating
                # a sparse score or treating it as a provider failure.
                # No ``search_profile`` is threaded into the sparse query: the
                # sparse representation is an inverted index with no HNSW graph,
                # so the store resolves ``search_params=None`` for it whatever
                # profile is named.  Passing one would imply a sweep width that
                # has nothing to act on.
                if embedding.sparse_indices:
                    remaining = deadline_seconds - (monotonic() - started)
                    if remaining <= 0:
                        raise LibraryConflict("library search deadline exceeded")
                    sparse_hits.extend(_safe_qdrant_read(
                        lambda timeout_seconds: self._qdrant.search_authorized_versions(
                            collection_name=collection, vector_name="sparse", authorized_versions=versions,
                            course_ref=course_ref, owner_user_id=owner, sparse_indices=embedding.sparse_indices,
                            sparse_values=embedding.sparse_values, limit=query_limit,
                            timeout_seconds=timeout_seconds,
                        ),
                        started=started,
                        deadline_seconds=float(deadline_seconds),
                        timeout_cap_seconds=self._qdrant_timeout_seconds,
                        safe_retry_count=self._safe_retry_count,
                        retry_backoff_seconds=self._safe_retry_backoff_seconds,
                    ))
        except Exception as error:
            log_metric("stage_failure", stage="qdrant_query", outcome="failure", provider="qdrant", duration_ms=max(0, int((perf_counter() - qdrant_started) * 1000)), input_candidates=len(candidates), error_class=type(error).__name__)
            raise
        if monotonic() - started > deadline_seconds:
            raise LibraryConflict("library search deadline exceeded")
        hits = tuple(
            fuse_global_weighted(
                dense_hits=dense_hits, sparse_hits=sparse_hits, limit=limit,
                dense_weight=self._fusion.dense_weight, sparse_weight=self._fusion.sparse_weight,
            )
            if self._fusion.fusion == "weighted"
            else fuse_global_rrf(dense_hits=dense_hits, sparse_hits=sparse_hits, limit=limit, k=2)
        )
        log_metric("stage_end", stage="qdrant_query", outcome="success", provider="qdrant", duration_ms=max(0, int((perf_counter() - qdrant_started) * 1000)), input_candidates=len(candidates), retrieved_candidates=len(hits), fallback=("dense_only" if not embedding.sparse_indices else "none"))
        return HybridLibrarySearchExecution(
            hits, embedding.dense, embedding.sparse_indices, embedding.sparse_values,
            embedding_revision if isinstance(embedding_revision, str) else None,
        )
