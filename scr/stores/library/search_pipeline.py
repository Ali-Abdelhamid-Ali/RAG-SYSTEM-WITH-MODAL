"""Retrieval-side library search over the index the library worker writes.

The writer owns the index.  ``scr/stores/library/pipeline.py`` (the ``library``
slice) extracts, embeds and writes points, and ``qdrant.py``/``hybrid_qdrant.py``
(also ``library``) own the physical collections, their provisioning and their
payload contract.  This module is the read side (the ``retrieval`` slice): it
embeds one query and reads only SQL-authorized, leased versions through the read
port the library publishes (``LibraryHybridIndexReader``).  The library serves
one index profile, ``hybrid-v1``; the dense-v1 pipeline was removed (D1).
It never provisions, writes or deletes, and the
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

from .contracts import LibraryConflict, LibrarySearchDeadlineExceeded
from .hybrid_qdrant import (
    HYBRID_INDEX_PROFILE,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridFusedSearchHit,
    LibraryHybridIndexReader,
    fuse_global_rrf,
    fuse_global_weighted,
)
from .pipeline import HYBRID_EMBEDDING_MODEL, MAX_HYBRID_INPUTS
from .qdrant import SEARCH_PROFILE_LIVE, SEARCH_PROFILE_RECALL

if TYPE_CHECKING:
    from .management import LibrarySearchCandidate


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
#: ``scr/integrations/raven_job_service.py`` builds the one hybrid
#: pipeline that both the student chat job runner and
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


def build_library_search_embedding_http_client(
    *, deadline_seconds: float = SEARCH_DEADLINE_SECONDS, max_connections: int | None = None,
) -> httpx.Client:
    """Build the interactive query transport within the total search deadline.

    ``max_connections`` (``RAVEN_LIBRARY_GATEWAY_MAX_CONNECTIONS``, capacity
    plan 2026-11-09) bounds open and kept-alive connections; ``None`` keeps
    httpx's 100, whose 5 s pool wait fails the 101st search of a burst.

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
    limits = {} if max_connections is None else {
        "limits": httpx.Limits(max_connections=max_connections, max_keepalive_connections=max_connections)
    }
    return httpx.Client(
        follow_redirects=False,
        timeout=httpx.Timeout(timeout_seconds, connect=10, pool=5),
        **limits,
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
            raise LibrarySearchDeadlineExceeded("library search deadline exceeded")
        timeout_seconds = max(1, min(int(timeout_cap_seconds), ceil(remaining)))
        try:
            return operation(timeout_seconds)
        except Exception as error:
            if not _is_safe_qdrant_read_failure(error) or attempt >= safe_retry_count:
                raise
            remaining = deadline_seconds - (monotonic() - started)
            delay = min(retry_backoff_seconds * (2**attempt), remaining)
            if delay <= 0:
                raise LibrarySearchDeadlineExceeded("library search deadline exceeded") from error
            sleep(delay)
    raise AssertionError("unreachable safe Qdrant retry loop")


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
        excluded_page_kinds: tuple[str, ...] = (),
        qdrant_batched: bool = False,
    ) -> None:
        self._fusion = fusion if fusion is not None else HybridFusionSettings()
        # Plan 2026-11-11 wave 2.2b (``RAVEN_LIBRARY_QDRANT_BATCHED``): several
        # search texts send every dense/sparse read in one ``query_batch_points``
        # per collection; one text keeps the old per-read calls.
        self._qdrant_batched = bool(qdrant_batched)
        # B14 (release 2026-11-08): page kinds left out of every search
        # (``PageKindSettings.excluded_kinds``); chunks indexed before the
        # classifier carry no ``page_kind`` and stay searchable.
        if not isinstance(excluded_page_kinds, tuple) or any(
                not isinstance(kind, str) or not kind for kind in excluded_page_kinds):
            raise ValueError("excluded page kinds must be a tuple of names")
        self._excluded_page_kinds = excluded_page_kinds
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
        include_page_kinds: tuple[str, ...] = (),
    ) -> list[HybridFusedSearchHit]:
        return list(self.search_with_query_vectors(
            query=query, candidates=candidates, owner_user_id=owner_user_id,
            deadline_seconds=deadline_seconds, per_version_limit=per_version_limit, limit=limit,
            search_profile=search_profile, include_page_kinds=include_page_kinds,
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
        include_page_kinds: tuple[str, ...] = (),
    ) -> HybridLibrarySearchExecution:
        executions = self.search_many_with_query_vectors(
            queries=(query,), candidates=candidates, owner_user_id=owner_user_id,
            deadline_seconds=deadline_seconds, per_version_limit=per_version_limit, limit=limit,
            capture_provenance=capture_provenance, search_profile=search_profile,
            include_page_kinds=include_page_kinds,
        )
        return executions[0]

    def search_many_with_query_vectors(
        self,
        *,
        queries: Sequence[str],
        candidates: Sequence["LibrarySearchCandidate"],
        owner_user_id: str,
        deadline_seconds: float = SEARCH_DEADLINE_SECONDS,
        per_version_limit: int = 8,
        limit: int = 20,
        capture_provenance: bool = False,
        search_profile: str = SEARCH_PROFILE_LIVE,
        include_page_kinds: tuple[str, ...] = (),
    ) -> tuple[HybridLibrarySearchExecution, ...]:
        """Search several texts under one deadline with one embedding request.

        Plan 2026-11-11 wave 2.2a: the question, its English rewrite and its
        sub-questions are embedded in one gateway call (the endpoint takes a
        list); each text then runs exactly the Qdrant reads and fusion one
        ``search_with_query_vectors`` call runs, in order.  One text is the
        old single search, line for line.
        """

        search_profile = _validated_search_profile(search_profile)
        # L7 (2026-11-10): a question about one whole document may read the
        # page kinds it names (its table of contents) that every other search
        # leaves out; a kind that is not excluded is already searched.
        if not isinstance(include_page_kinds, tuple) or any(
                not isinstance(kind, str) or not kind for kind in include_page_kinds):
            raise LibraryConflict("hybrid search page-kind inclusion is invalid")
        excluded_page_kinds = tuple(kind for kind in self._excluded_page_kinds if kind not in include_page_kinds)
        texts = tuple(queries) if isinstance(queries, (list, tuple)) else ()
        if (
            not texts
            or len(texts) > MAX_HYBRID_INPUTS
            or any(not isinstance(text, str) or not text.strip() for text in texts)
            or not isinstance(owner_user_id, str) or not owner_user_id
        ):
            raise LibraryConflict("hybrid search input is invalid")
        if not isinstance(capture_provenance, bool):
            raise LibraryConflict("hybrid search capture policy is invalid")
        if not 1 <= deadline_seconds <= SEARCH_DEADLINE_SECONDS or not 1 <= per_version_limit <= 20 or not 1 <= limit <= 50:
            raise LibraryConflict("hybrid search limit is invalid")
        if not candidates:
            return tuple(HybridLibrarySearchExecution((), (), (), ()) for _ in texts)
        if any(candidate.index_profile != HYBRID_INDEX_PROFILE for candidate in candidates):
            raise LibraryConflict("hybrid search requires only hybrid library candidates")
        # One query pair per (scope, course): a multi-course selection (the
        # dense-v1 path served it before D1) is searched course by course, and
        # every raw ranking is fused globally below.
        grouped: dict[tuple[str, str], dict[UUID, UUID]] = {}
        seen_versions: set[UUID] = set()
        for candidate in candidates:
            if candidate.scope not in ("public", "private"):
                raise LibraryConflict("hybrid search candidate scope is invalid")
            if not isinstance(candidate.course_ref, str) or not candidate.course_ref:
                raise LibraryConflict("hybrid search requires an authorized course")
            if candidate.version_id in seen_versions:
                raise LibraryConflict("hybrid search candidate version is duplicated")
            seen_versions.add(candidate.version_id)
            grouped.setdefault((candidate.scope, candidate.course_ref), {})[candidate.version_id] = candidate.resource_id
        started = monotonic()
        remaining = deadline_seconds - (monotonic() - started)
        if remaining <= 0:
            raise LibrarySearchDeadlineExceeded("library search deadline exceeded")
        embedding_started = perf_counter()
        log_metric("stage_begin", stage="query_embedding", provider="gateway", model=HYBRID_EMBEDDING_MODEL)
        try:
            provenance_method = getattr(self._embedder, "embed_texts_with_provenance", None)
            result = (
                provenance_method(list(texts), timeout_seconds=min(110, max(1, remaining)))
                if capture_provenance and callable(provenance_method)
                else None
            )
            embedded = list(getattr(result, "embeddings")) if result is not None else self._embedder.embed_texts(
                list(texts), timeout_seconds=min(110, max(1, remaining)),
            )
            embedding_revision = getattr(result, "model_revision", None) if result is not None else None
        except Exception as error:
            log_metric("stage_failure", stage="query_embedding", outcome="failure", provider="gateway", model=HYBRID_EMBEDDING_MODEL, duration_ms=max(0, int((perf_counter() - embedding_started) * 1000)), error_class=type(error).__name__)
            raise
        log_metric("stage_end", stage="query_embedding", outcome="success", provider="gateway", model=HYBRID_EMBEDDING_MODEL, duration_ms=max(0, int((perf_counter() - embedding_started) * 1000)), count=len(texts))
        if len(embedded) != len(texts) or monotonic() - started > deadline_seconds:
            raise LibrarySearchDeadlineExceeded("library search deadline exceeded")
        revision = embedding_revision if isinstance(embedding_revision, str) else None
        if (
            self._qdrant_batched
            and len(embedded) > 1
            and callable(getattr(self._qdrant, "search_authorized_versions_many", None))
        ):
            return self._search_embedded_batched(
                embedded=embedded, grouped=grouped, candidates=candidates, owner_user_id=owner_user_id,
                started=started, deadline_seconds=deadline_seconds, per_version_limit=per_version_limit,
                limit=limit, search_profile=search_profile, excluded_page_kinds=excluded_page_kinds,
                embedding_revision=revision,
            )
        return tuple(
            self._search_embedded(
                embedding=embedding, grouped=grouped, candidates=candidates, owner_user_id=owner_user_id,
                started=started, deadline_seconds=deadline_seconds, per_version_limit=per_version_limit,
                limit=limit, search_profile=search_profile, excluded_page_kinds=excluded_page_kinds,
                embedding_revision=revision,
            )
            for embedding in embedded
        )

    def _search_embedded_batched(
        self, *, embedded, grouped: dict[tuple[str, str], dict[UUID, UUID]],
        candidates: Sequence["LibrarySearchCandidate"], owner_user_id: str, started: float,
        deadline_seconds: float, per_version_limit: int, limit: int, search_profile: str,
        excluded_page_kinds: tuple[str, ...], embedding_revision: str | None,
    ) -> tuple[HybridLibrarySearchExecution, ...]:
        """The reads of every text in one batched call; each text fused exactly as alone.

        The reads are listed in the single path's order (course groups sorted;
        dense, then sparse when the text has lexical terms), so each text's
        dense and sparse lists -- and therefore its fusion -- are the ones the
        single path builds.
        """

        query_limit = min(100, max(limit, per_version_limit))
        searches: list[dict[str, object]] = []
        owners: list[tuple[int, str]] = []
        for position, embedding in enumerate(embedded):
            for (scope, course_ref), versions in sorted(grouped.items()):
                collection = HYBRID_STUDENT_COLLECTION if scope == "private" else HYBRID_UNIVERSITY_COLLECTION
                owner = owner_user_id if scope == "private" else None
                common = dict(collection_name=collection, authorized_versions=versions, course_ref=course_ref,
                              owner_user_id=owner, limit=query_limit, excluded_page_kinds=excluded_page_kinds)
                searches.append({**common, "vector_name": "dense", "dense_query": embedding.dense,
                                 "search_profile": search_profile})
                owners.append((position, "dense"))
                if embedding.sparse_indices:
                    searches.append({**common, "vector_name": "sparse", "sparse_indices": embedding.sparse_indices,
                                     "sparse_values": embedding.sparse_values})
                    owners.append((position, "sparse"))
        qdrant_started = perf_counter()
        log_metric("stage_begin", stage="qdrant_query", provider="qdrant", input_candidates=len(candidates))
        try:
            results = _safe_qdrant_read(
                lambda timeout_seconds: self._qdrant.search_authorized_versions_many(
                    searches=searches, timeout_seconds=timeout_seconds,
                ),
                started=started,
                deadline_seconds=float(deadline_seconds),
                timeout_cap_seconds=self._qdrant_timeout_seconds,
                safe_retry_count=self._safe_retry_count,
                retry_backoff_seconds=self._safe_retry_backoff_seconds,
            )
            if not isinstance(results, list) or len(results) != len(searches):
                raise LibraryConflict("hybrid batched search response is invalid")
        except Exception as error:
            log_metric("stage_failure", stage="qdrant_query", outcome="failure", provider="qdrant", duration_ms=max(0, int((perf_counter() - qdrant_started) * 1000)), input_candidates=len(candidates), error_class=type(error).__name__)
            raise
        if monotonic() - started > deadline_seconds:
            raise LibrarySearchDeadlineExceeded("library search deadline exceeded")
        dense: list[list[object]] = [[] for _ in embedded]
        sparse: list[list[object]] = [[] for _ in embedded]
        for (position, kind), hits in zip(owners, results, strict=True):
            (dense if kind == "dense" else sparse)[position].extend(hits)
        executions = tuple(
            HybridLibrarySearchExecution(
                tuple(self._fuse(dense_hits=dense[position], sparse_hits=sparse[position], limit=limit)),
                embedding.dense, embedding.sparse_indices, embedding.sparse_values, embedding_revision,
            )
            for position, embedding in enumerate(embedded)
        )
        log_metric("stage_end", stage="qdrant_query", outcome="success", provider="qdrant", duration_ms=max(0, int((perf_counter() - qdrant_started) * 1000)), input_candidates=len(candidates), retrieved_candidates=sum(len(item.hits) for item in executions), count=len(searches))
        return executions

    def _fuse(self, *, dense_hits: list[object], sparse_hits: list[object], limit: int) -> list[HybridFusedSearchHit]:
        if self._fusion.fusion == "weighted":
            return fuse_global_weighted(
                dense_hits=dense_hits, sparse_hits=sparse_hits, limit=limit,
                dense_weight=self._fusion.dense_weight, sparse_weight=self._fusion.sparse_weight,
            )
        return fuse_global_rrf(dense_hits=dense_hits, sparse_hits=sparse_hits, limit=limit, k=2)

    def _search_embedded(
        self, *, embedding, grouped: dict[tuple[str, str], dict[UUID, UUID]],
        candidates: Sequence["LibrarySearchCandidate"], owner_user_id: str, started: float,
        deadline_seconds: float, per_version_limit: int, limit: int, search_profile: str,
        excluded_page_kinds: tuple[str, ...], embedding_revision: str | None,
    ) -> HybridLibrarySearchExecution:
        query_limit = min(100, max(limit, per_version_limit))
        dense_hits: list[object] = []
        sparse_hits: list[object] = []
        qdrant_started = perf_counter()
        log_metric("stage_begin", stage="qdrant_query", provider="qdrant", input_candidates=len(candidates))
        try:
            for (scope, course_ref), versions in sorted(grouped.items()):
                remaining = deadline_seconds - (monotonic() - started)
                if remaining <= 0:
                    raise LibrarySearchDeadlineExceeded("library search deadline exceeded")
                collection = HYBRID_STUDENT_COLLECTION if scope == "private" else HYBRID_UNIVERSITY_COLLECTION
                owner = owner_user_id if scope == "private" else None
                dense_hits.extend(_safe_qdrant_read(
                    lambda timeout_seconds: self._qdrant.search_authorized_versions(
                        collection_name=collection, vector_name="dense", authorized_versions=versions,
                        course_ref=course_ref, owner_user_id=owner, dense_query=embedding.dense,
                        limit=query_limit, timeout_seconds=timeout_seconds,
                        search_profile=search_profile, excluded_page_kinds=excluded_page_kinds,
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
                        raise LibrarySearchDeadlineExceeded("library search deadline exceeded")
                    sparse_hits.extend(_safe_qdrant_read(
                        lambda timeout_seconds: self._qdrant.search_authorized_versions(
                            collection_name=collection, vector_name="sparse", authorized_versions=versions,
                            course_ref=course_ref, owner_user_id=owner, sparse_indices=embedding.sparse_indices,
                            sparse_values=embedding.sparse_values, limit=query_limit,
                            timeout_seconds=timeout_seconds, excluded_page_kinds=excluded_page_kinds,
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
            raise LibrarySearchDeadlineExceeded("library search deadline exceeded")
        hits = tuple(self._fuse(dense_hits=dense_hits, sparse_hits=sparse_hits, limit=limit))
        log_metric("stage_end", stage="qdrant_query", outcome="success", provider="qdrant", duration_ms=max(0, int((perf_counter() - qdrant_started) * 1000)), input_candidates=len(candidates), retrieved_candidates=len(hits), fallback=("dense_only" if not embedding.sparse_indices else "none"))
        return HybridLibrarySearchExecution(
            hits, embedding.dense, embedding.sparse_indices, embedding.sparse_values, embedding_revision,
        )
