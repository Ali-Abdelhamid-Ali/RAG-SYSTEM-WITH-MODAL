"""Isolated named-vector storage for the experimental BGE-M3 hybrid profile.

This module deliberately does not modify the existing dense collections.  A
version must be durably assigned ``hybrid-v1`` by the SQL core before a worker
uses these physical collections.
"""
from __future__ import annotations

from scr.telemetry.client import ObservedSyncClient
from scr.telemetry.vocabulary import QDRANT_OPERATIONS
from scr.observability import SafeStageTimer, operational_stages_enabled

from dataclasses import dataclass
from hashlib import sha256
import json
import math
import os
from time import monotonic
from typing import Any, Iterable, Literal, Mapping, Protocol, Sequence, get_args
from uuid import NAMESPACE_URL, UUID, uuid5

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchAny,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    QueryRequest,
    SparseVector,
)

from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as HYBRID_MODEL_REVISION
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import HYBRID_MODEL

from .page_kind import PageKindSettings
from .qdrant import (
    AdjacentRequest,
    LibraryAdjacentChunk,
    LibraryQdrantError,
    LibraryQdrantSettings,
    SEARCH_PROFILE_LIVE,
    VECTOR_SIZE,
    build_library_qdrant_client,
    close_library_qdrant_client,
    require_known_collection,
    validate_lms_payload_fields,
)

HYBRID_UNIVERSITY_COLLECTION = "university_materials_hybrid_v1"
HYBRID_STUDENT_COLLECTION = "student_materials_hybrid_v1"
HYBRID_DENSE_VECTOR = "dense"
HYBRID_SPARSE_VECTOR = "sparse"
HYBRID_INDEX_PROFILE = "hybrid-v1"
MAX_HYBRID_UPSERT_POINTS = 16
#: B1: the most versions one authorized search may name (the ceiling of
#: ``RAVEN_LIBRARY_SEARCH_MAX_RESOURCES``), and how many one Qdrant ``MatchAny``
#: query carries (``RAVEN_LIBRARY_QDRANT_VERSION_BATCH``, 50..1000, default 500).
MAX_AUTHORIZED_VERSIONS = 5_000
#: B12: point ids one resume ``retrieve`` names.
MAX_RESUME_RETRIEVE_POINTS = 256
QDRANT_VERSION_BATCH_ENV = "RAVEN_LIBRARY_QDRANT_VERSION_BATCH"
DEFAULT_QDRANT_VERSION_BATCH = 500
QDRANT_VERSION_BATCH_RANGE = (50, 1_000)


def _checked_version_batch_size(value: object) -> int:
    low, high = QDRANT_VERSION_BATCH_RANGE
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{QDRANT_VERSION_BATCH_ENV} must be an integer {low}..{high}")
    return value


def hybrid_version_batch_size_from_environment(environ: Mapping[str, str] | None = None) -> int:
    """``RAVEN_LIBRARY_QDRANT_VERSION_BATCH``, validated (B1)."""
    env = os.environ if environ is None else environ
    raw = (env.get(QDRANT_VERSION_BATCH_ENV) or "").strip()
    try:
        return _checked_version_batch_size(int(raw) if raw else DEFAULT_QDRANT_VERSION_BATCH)
    except ValueError:
        raise ValueError(f"{QDRANT_VERSION_BATCH_ENV} must be an integer 50..1000") from None

_HYBRID_INDEXES: dict[str, dict[str, PayloadSchemaType]] = {
    # ``lesson_ref`` and ``component``: payload version 2 (M13); public only:
    # a private upload never carries either.  Every field a ``FieldCondition``
    # filters on is indexed, so no filter falls back to a payload scan.
    HYBRID_UNIVERSITY_COLLECTION: {
        "version_id": PayloadSchemaType.KEYWORD,
        "course_ref": PayloadSchemaType.KEYWORD,
        "chapter_ref": PayloadSchemaType.KEYWORD,
        "index_profile": PayloadSchemaType.KEYWORD,
        "extraction_manifest_digest": PayloadSchemaType.KEYWORD,
        "lesson_ref": PayloadSchemaType.KEYWORD,
        "component": PayloadSchemaType.KEYWORD,
    },
    HYBRID_STUDENT_COLLECTION: {
        "version_id": PayloadSchemaType.KEYWORD,
        "owner_user_id": PayloadSchemaType.KEYWORD,
        "course_ref": PayloadSchemaType.KEYWORD,
        "chapter_ref": PayloadSchemaType.KEYWORD,
        "index_profile": PayloadSchemaType.KEYWORD,
        "extraction_manifest_digest": PayloadSchemaType.KEYWORD,
    },
}


def _remaining_timeout(deadline: float | None) -> int | None:
    if deadline is None:
        return None
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("hybrid search deadline exceeded")
    # Qdrant accepts integer seconds; round up to retain its minimum of one.
    return math.ceil(remaining)


class HybridQdrantError(LibraryQdrantError):
    """Hybrid Qdrant data was unavailable or outside the profile contract."""


@dataclass(frozen=True, slots=True)
class HybridLibraryVectorPoint:
    """One deterministic point with independently validated dense/sparse data."""

    id: UUID
    dense: tuple[float, ...]
    sparse_indices: tuple[int, ...]
    sparse_values: tuple[float, ...]
    payload: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class HybridRawSearchHit:
    """One raw Qdrant result.  ``score`` is never an RRF-derived score."""

    id: UUID
    score: float
    payload: Mapping[str, object]
    collection_name: str
    vector_name: str


#: How a hybrid hit's ``fused_rank_score`` was computed.  ``rrf-v1``: the
#: reciprocal rank in (0, 1].  ``weighted-v1``: the BGE-M3 paper's weighted
#: score sum ``w_dense * dense + w_sparse * sparse`` (> 0).
HybridScoreBasis = Literal["rrf-v1", "weighted-v1"]
HYBRID_SCORE_BASES: tuple[str, ...] = get_args(HybridScoreBasis)


@dataclass(frozen=True, slots=True)
class HybridFusedSearchHit:
    """A global fused ordering while retaining each raw vector score separately."""

    id: UUID
    payload: Mapping[str, object]
    collection_name: str
    dense_score: float | None
    sparse_score: float | None
    fused_rank_score: float
    score_basis: HybridScoreBasis = "rrf-v1"


def hybrid_point_id(*, collection_name: str, version_id: UUID, chunk_index: int) -> UUID:
    """The stable point ID of one chunk (written at index time, read by neighbours)."""

    return uuid5(NAMESPACE_URL, f"raven-library:{collection_name}:{version_id}:{chunk_index}")


class LibraryHybridIndexReader(Protocol):
    """The read port the library publishes over its hybrid collections.

    ``LibraryHybridQdrantStore`` also provisions, upserts and deletes; the
    ``retrieval`` slice's hybrid search is typed against this port and sees
    only these non-mutating operations.  ``verify_ready`` never creates a
    collection.
    """

    def close(self) -> None: ...

    def verify_ready(self) -> None: ...

    def search_authorized_versions(
        self,
        *,
        collection_name: str,
        vector_name: str,
        authorized_versions: Mapping[UUID, UUID],
        course_ref: str,
        limit: int,
        dense_query: tuple[float, ...] | None = None,
        sparse_indices: tuple[int, ...] = (),
        sparse_values: tuple[float, ...] = (),
        owner_user_id: str | None = None,
        timeout_seconds: int | None = None,
        search_profile: str = SEARCH_PROFILE_LIVE,
        excluded_page_kinds: tuple[str, ...] = (),
    ) -> list[HybridRawSearchHit]: ...

    def search_authorized_versions_many(
        self, *, searches: Sequence[Mapping[str, Any]], timeout_seconds: int | None = None,
    ) -> list[list[HybridRawSearchHit]]: ...

    def fetch_authorized_adjacent_chunks(
        self,
        *,
        collection_name: str,
        version_id: UUID,
        resource_id: UUID,
        course_ref: str,
        extraction_manifest_digest: str,
        neighbor_indexes: tuple[int, ...],
        owner_user_id: str | None = None,
        timeout_seconds: int | None = None,
    ) -> list[LibraryAdjacentChunk]: ...

    def fetch_authorized_adjacent_points(
        self, *, collection_name: str, requests: Sequence[AdjacentRequest], timeout_seconds: int | None = None,
    ) -> list[list[LibraryAdjacentChunk]]: ...


@dataclass(frozen=True, slots=True)
class _PreparedSearch:
    """One validated ``search_authorized_versions`` call: its requests and what checks the answer."""

    collection_name: str
    vector_name: str
    course_ref: str
    owner_user_id: str | None
    normalized: dict[str, str]
    limit: int
    requests: tuple[QueryRequest, ...]


class LibraryHybridQdrantStore:
    """Provision and operate only versioned hybrid collections.

    Collection provisioning never recreates an existing collection.  Readback
    validates complete payload provenance; vectors are deliberately omitted
    from readback to avoid copying model output into logs or memory twice.
    """

    def __init__(
        self, *, settings: LibraryQdrantSettings | None = None, url: str | None = None,
        api_key: str | None = None, client: QdrantClient | None = None,
        version_batch_size: int | None = None,
    ) -> None:
        # D3: the entry points build ``LibraryQdrantSettings`` once and pass
        # it; ``None`` reads the environment here (tools and tests).
        self._settings = settings if settings is not None else LibraryQdrantSettings.from_environment()
        # B1: a selection larger than one batch is queried batch by batch.
        self._version_batch_size = (
            hybrid_version_batch_size_from_environment() if version_batch_size is None
            else _checked_version_batch_size(version_batch_size)
        )
        if client is None:
            # The one bounded client shape: a student-facing retrieval call
            # never waits on an unbounded Qdrant timeout.
            client = build_library_qdrant_client(
                settings=self._settings, url=url, api_key=api_key, error_type=HybridQdrantError
            )
        self._client = ObservedSyncClient(client, timer_factory=SafeStageTimer.begin,
                                          enabled=operational_stages_enabled, stage="qdrant_request",
                                          provider="qdrant", operations=QDRANT_OPERATIONS,
                                          operation_field="qdrant_operation")

    def close(self) -> None:
        close_library_qdrant_client(self._client)

    def provision(self) -> None:
        existing = {item.name for item in self._client.get_collections().collections}
        for name, indexes in _HYBRID_INDEXES.items():
            if name not in existing:
                # The dense tuning must be attached to the ``dense`` named
                # vector.  Qdrant silently ignores a collection-level
                # ``hnsw_config`` for named vectors, so passing it there would
                # look configured and do nothing.
                self._client.create_collection(
                    collection_name=name,
                    vectors_config={HYBRID_DENSE_VECTOR: self._settings.dense_vector_params()},
                    sparse_vectors_config={HYBRID_SPARSE_VECTOR: self._settings.sparse_vector_params()},
                    optimizers_config=self._settings.optimizers_config(),
                )
            self._validate_collection(name)
            schema = getattr(self._client.get_collection(name), "payload_schema", None)
            if schema is None:
                raise HybridQdrantError("Qdrant did not return hybrid payload-index metadata")
            for field, kind in indexes.items():
                if field not in schema:
                    self._client.create_payload_index(collection_name=name, field_name=field, field_schema=kind, wait=True)
            self._validate_indexes(name, indexes)

    def verify_ready(self) -> None:
        existing = {item.name for item in self._client.get_collections().collections}
        if set(_HYBRID_INDEXES) - existing:
            raise HybridQdrantError("hybrid Qdrant collections are not provisioned")
        for name, indexes in _HYBRID_INDEXES.items():
            self._validate_collection(name)
            self._validate_indexes(name, indexes)

    def upsert_verified(self, *, collection_name: str, points: Iterable[HybridLibraryVectorPoint], heartbeat=None) -> None:
        self._require_collection(collection_name)
        materialized = list(points)
        if not materialized:
            raise HybridQdrantError("hybrid index requires at least one chunk")
        expected: dict[str, str] = {}
        structs: list[PointStruct] = []
        ids: list[str] = []
        for point in materialized:
            point_id = str(point.id)
            if point_id in expected:
                raise HybridQdrantError("hybrid point IDs must be unique")
            self._validate_dense(point.dense)
            self._validate_sparse(point.sparse_indices, point.sparse_values)
            payload = dict(point.payload)
            self._validate_payload(payload, collection_name=collection_name)
            try:
                expected[point_id] = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError) as error:
                raise HybridQdrantError("hybrid payload is not JSON-safe") from error
            vector: dict[str, Any] = {HYBRID_DENSE_VECTOR: list(point.dense)}
            if point.sparse_indices:
                vector[HYBRID_SPARSE_VECTOR] = SparseVector(indices=list(point.sparse_indices), values=list(point.sparse_values))
            structs.append(PointStruct(id=point_id, vector=vector, payload=payload))
            ids.append(point_id)
        for start in range(0, len(structs), MAX_HYBRID_UPSERT_POINTS):
            if heartbeat is not None:
                heartbeat()
            batch, batch_ids = structs[start : start + MAX_HYBRID_UPSERT_POINTS], ids[start : start + MAX_HYBRID_UPSERT_POINTS]
            self._client.upsert(collection_name=collection_name, points=batch, wait=True)
            returned = self._client.retrieve(collection_name=collection_name, ids=batch_ids, with_payload=True, with_vectors=False)
            actual = {str(point.id): dict(point.payload or {}) for point in returned}
            if set(actual) != set(batch_ids):
                raise HybridQdrantError("hybrid Qdrant readback did not contain every indexed chunk")
            for point_id in batch_ids:
                try:
                    canonical = json.dumps(actual[point_id], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                except (TypeError, ValueError) as error:
                    raise HybridQdrantError("hybrid Qdrant readback payload is not JSON-safe") from error
                if canonical != expected[point_id]:
                    raise HybridQdrantError("hybrid Qdrant readback did not preserve chunk provenance")

    def retrieve_payloads(self, *, collection_name: str, point_ids: Sequence[UUID]) -> dict[UUID, dict[str, object]]:
        """The payloads of the points that exist among ``point_ids`` (B12 resume); no vectors.

        Read in ``MAX_RESUME_RETRIEVE_POINTS`` batches; each payload is
        validated like any readback, so a corrupt point is refused, not reused.
        """
        self._require_collection(collection_name)
        found: dict[UUID, dict[str, object]] = {}
        ordered = [str(point_id) for point_id in point_ids]
        for start in range(0, len(ordered), MAX_RESUME_RETRIEVE_POINTS):
            returned = self._client.retrieve(collection_name=collection_name, ids=ordered[start:start + MAX_RESUME_RETRIEVE_POINTS],
                                             with_payload=True, with_vectors=False)
            for point in returned:
                payload = dict(point.payload or {})
                self._validate_payload(payload, collection_name=collection_name)
                found[UUID(str(point.id))] = payload
        return found

    def delete_version(self, *, collection_name: str, version_id: UUID) -> None:
        self._require_collection(collection_name)
        self._client.delete(
            collection_name=collection_name,
            points_selector=FilterSelector(filter=Filter(must=[FieldCondition(key="version_id", match=MatchValue(value=str(version_id)))])),
            wait=True,
        )

    def search_authorized_version(
        self,
        *,
        collection_name: str,
        vector_name: str,
        version_id: UUID,
        course_ref: str,
        limit: int,
        dense_query: tuple[float, ...] | None = None,
        sparse_indices: tuple[int, ...] = (),
        sparse_values: tuple[float, ...] = (),
        owner_user_id: str | None = None,
        timeout_seconds: int | None = None,
        search_profile: str = SEARCH_PROFILE_LIVE,
    ) -> list[HybridRawSearchHit]:
        """Run one profile- and authorization-filtered raw vector query."""
        self._require_collection(collection_name)
        search_params = self._search_params(vector_name, search_profile)
        if vector_name == HYBRID_DENSE_VECTOR:
            if dense_query is None:
                raise HybridQdrantError("hybrid dense query is missing")
            self._validate_dense(dense_query)
            query: list[float] | SparseVector = list(dense_query)
        elif vector_name == HYBRID_SPARSE_VECTOR:
            self._validate_sparse(sparse_indices, sparse_values, allow_empty=False)
            query = SparseVector(indices=list(sparse_indices), values=list(sparse_values))
        else:
            raise HybridQdrantError("hybrid query vector is invalid")
        if not isinstance(course_ref, str) or not course_ref or not 1 <= limit <= 100:
            raise HybridQdrantError("hybrid search filter is invalid")
        if timeout_seconds is not None and not 1 <= timeout_seconds <= 120:
            raise HybridQdrantError("hybrid search timeout is invalid")
        conditions = [
            FieldCondition(key="version_id", match=MatchValue(value=str(version_id))),
            FieldCondition(key="course_ref", match=MatchValue(value=course_ref)),
            FieldCondition(key="index_profile", match=MatchValue(value=HYBRID_INDEX_PROFILE)),
        ]
        if collection_name == HYBRID_STUDENT_COLLECTION:
            if not isinstance(owner_user_id, str) or not owner_user_id:
                raise HybridQdrantError("hybrid private search requires an owner filter")
            conditions.append(FieldCondition(key="owner_user_id", match=MatchValue(value=owner_user_id)))
        elif owner_user_id is not None:
            raise HybridQdrantError("hybrid public search must not carry a private owner filter")
        result = self._client.query_points(
            collection_name=collection_name,
            query=query,
            query_filter=Filter(must=conditions),
            limit=limit,
            with_payload=True,
            with_vectors=False,
            timeout=timeout_seconds,
            using=vector_name,
            search_params=search_params,
        )
        points = getattr(result, "points", result)
        if not isinstance(points, list):
            raise HybridQdrantError("hybrid Qdrant search response is invalid")
        hits: list[HybridRawSearchHit] = []
        for point in points:
            try:
                point_id, score, payload = UUID(str(point.id)), float(point.score), dict(point.payload or {})
            except (TypeError, ValueError, AttributeError) as error:
                raise HybridQdrantError("hybrid Qdrant search response is invalid") from error
            if not math.isfinite(score):
                raise HybridQdrantError("hybrid Qdrant search score is invalid")
            self._validate_payload(payload, collection_name=collection_name)
            if payload.get("version_id") != str(version_id) or payload.get("course_ref") != course_ref:
                raise HybridQdrantError("hybrid Qdrant search crossed an authorization filter")
            if collection_name == HYBRID_STUDENT_COLLECTION and payload.get("owner_user_id") != owner_user_id:
                raise HybridQdrantError("hybrid Qdrant search crossed an authorization filter")
            hits.append(HybridRawSearchHit(point_id, score, payload, collection_name, vector_name))
        return hits

    def search_authorized_versions(
        self,
        *,
        collection_name: str,
        vector_name: str,
        authorized_versions: Mapping[UUID, UUID],
        course_ref: str,
        limit: int,
        dense_query: tuple[float, ...] | None = None,
        sparse_indices: tuple[int, ...] = (),
        sparse_values: tuple[float, ...] = (),
        owner_user_id: str | None = None,
        timeout_seconds: int | None = None,
        search_profile: str = SEARCH_PROFILE_LIVE,
        excluded_page_kinds: tuple[str, ...] = (),
    ) -> list[HybridRawSearchHit]:
        """Query all already-authorized versions for one physical scope once.

        ``excluded_page_kinds`` (B14) leaves out chunks whose ``page_kind``
        is named (``RAVEN_LIBRARY_SEARCH_EXCLUDED_PAGE_KINDS``); a point
        indexed before B14 has no ``page_kind`` and is never left out.

        The caller groups candidates by their server-verified scope/course and
        invokes this at most once per physical collection and representation.
        Every returned point is checked again against the exact version→resource
        mapping before it crosses the Qdrant boundary.
        """
        prepared = self._prepare_search(
            collection_name=collection_name, vector_name=vector_name, authorized_versions=authorized_versions,
            course_ref=course_ref, limit=limit, dense_query=dense_query, sparse_indices=sparse_indices,
            sparse_values=sparse_values, owner_user_id=owner_user_id, search_profile=search_profile,
            excluded_page_kinds=excluded_page_kinds,
        )
        if timeout_seconds is not None and not 1 <= timeout_seconds <= 120:
            raise HybridQdrantError("hybrid search timeout is invalid")
        deadline = None if timeout_seconds is None else monotonic() + timeout_seconds
        batches: list[list] = []
        for request in prepared.requests:
            result = self._client.query_points(
                collection_name=collection_name,
                query=request.query,
                query_filter=request.filter,
                limit=request.limit,
                with_payload=True,
                with_vectors=False,
                timeout=_remaining_timeout(deadline),
                using=request.using,
                search_params=request.params,
            )
            batches.append(getattr(result, "points", result))
        return self._finish_search(prepared, batches)

    def search_authorized_versions_many(
        self, *, searches: Sequence[Mapping[str, Any]], timeout_seconds: int | None = None,
    ) -> list[list[HybridRawSearchHit]]:
        """Several ``search_authorized_versions`` calls in one ``query_batch_points`` per collection.

        Plan 2026-11-11 wave 2.2b: each entry holds the keyword arguments of
        one ``search_authorized_versions`` call (no timeout).  Every entry is
        prepared and checked by the same code as a single call -- the same
        filters (version batches, course, profile, owner, excluded page kinds),
        the same payload re-validation and the same merge -- and the results
        come back in entry order.  Only the transport differs: Qdrant answers
        a list of the same query requests in one round trip.
        """

        if not isinstance(searches, (list, tuple)) or not searches:
            raise HybridQdrantError("hybrid batched search is invalid")
        if timeout_seconds is not None and not 1 <= timeout_seconds <= 120:
            raise HybridQdrantError("hybrid search timeout is invalid")
        prepared = [self._prepare_search(**dict(search)) for search in searches]
        by_collection: dict[str, list[int]] = {}
        for position, item in enumerate(prepared):
            by_collection.setdefault(item.collection_name, []).append(position)
        deadline = None if timeout_seconds is None else monotonic() + timeout_seconds
        batches: list[list[list]] = [[] for _ in prepared]
        for collection, positions in by_collection.items():
            requests = [request for position in positions for request in prepared[position].requests]
            responses = self._client.query_batch_points(
                collection_name=collection, requests=requests, timeout=_remaining_timeout(deadline),
            )
            if not isinstance(responses, list) or len(responses) != len(requests):
                raise HybridQdrantError("hybrid Qdrant search response is invalid")
            cursor = 0
            for position in positions:
                count = len(prepared[position].requests)
                batches[position] = [getattr(item, "points", item) for item in responses[cursor:cursor + count]]
                cursor += count
        return [self._finish_search(item, batch) for item, batch in zip(prepared, batches, strict=True)]

    def _prepare_search(
        self, *, collection_name: str, vector_name: str, authorized_versions: Mapping[UUID, UUID],
        course_ref: str, limit: int, dense_query: tuple[float, ...] | None = None,
        sparse_indices: tuple[int, ...] = (), sparse_values: tuple[float, ...] = (),
        owner_user_id: str | None = None, search_profile: str = SEARCH_PROFILE_LIVE,
        excluded_page_kinds: tuple[str, ...] = (),
    ) -> "_PreparedSearch":
        self._require_collection(collection_name)
        search_params = self._search_params(vector_name, search_profile)
        if not authorized_versions or len(authorized_versions) > MAX_AUTHORIZED_VERSIONS:
            raise HybridQdrantError("hybrid authorized version set is invalid")
        normalized: dict[str, str] = {}
        for version_id, resource_id in authorized_versions.items():
            if not isinstance(version_id, UUID) or not isinstance(resource_id, UUID):
                raise HybridQdrantError("hybrid authorized version set is invalid")
            normalized[str(version_id)] = str(resource_id)
        if vector_name == HYBRID_DENSE_VECTOR:
            if dense_query is None:
                raise HybridQdrantError("hybrid dense query is missing")
            self._validate_dense(dense_query)
            query: list[float] | SparseVector = list(dense_query)
        elif vector_name == HYBRID_SPARSE_VECTOR:
            self._validate_sparse(sparse_indices, sparse_values, allow_empty=False)
            query = SparseVector(indices=list(sparse_indices), values=list(sparse_values))
        else:
            raise HybridQdrantError("hybrid query vector is invalid")
        if not isinstance(course_ref, str) or not course_ref or not 1 <= limit <= 100:
            raise HybridQdrantError("hybrid search filter is invalid")
        conditions = [
            FieldCondition(key="course_ref", match=MatchValue(value=course_ref)),
            FieldCondition(key="index_profile", match=MatchValue(value=HYBRID_INDEX_PROFILE)),
        ]
        if collection_name == HYBRID_STUDENT_COLLECTION:
            if not isinstance(owner_user_id, str) or not owner_user_id:
                raise HybridQdrantError("hybrid private search requires an owner filter")
            conditions.append(FieldCondition(key="owner_user_id", match=MatchValue(value=owner_user_id)))
        elif owner_user_id is not None:
            raise HybridQdrantError("hybrid public search must not carry a private owner filter")
        # B1: ``MatchAny`` over at most one batch of versions per query.  The
        # top ``limit`` of the union is the top ``limit`` of the per-batch top
        # ``limit`` lists, so the merged result equals one query over all.
        if not isinstance(excluded_page_kinds, tuple) or any(
                not isinstance(kind, str) or not kind for kind in excluded_page_kinds):
            raise HybridQdrantError("hybrid excluded page kinds are invalid")
        excluded = [FieldCondition(key="page_kind", match=MatchAny(any=sorted(set(excluded_page_kinds))))] \
            if excluded_page_kinds else []
        ordered_versions = sorted(normalized)
        requests = tuple(
            QueryRequest(
                query=query,
                filter=Filter(must=[
                    FieldCondition(
                        key="version_id",
                        match=MatchAny(any=ordered_versions[start:start + self._version_batch_size]),
                    ),
                    *conditions,
                ], must_not=excluded or None),
                limit=limit, with_payload=True, with_vector=False, using=vector_name, params=search_params,
            )
            for start in range(0, len(ordered_versions), self._version_batch_size)
        )
        return _PreparedSearch(
            collection_name=collection_name, vector_name=vector_name, course_ref=course_ref,
            owner_user_id=owner_user_id, normalized=normalized, limit=limit, requests=requests,
        )

    def _finish_search(self, prepared: "_PreparedSearch", batches: Sequence[object]) -> list[HybridRawSearchHit]:
        points: list = []
        for batch_points in batches:
            if not isinstance(batch_points, list):
                raise HybridQdrantError("hybrid Qdrant search response is invalid")
            points.extend(batch_points)
        collection_name, normalized = prepared.collection_name, prepared.normalized
        hits: list[HybridRawSearchHit] = []
        for point in points:
            try:
                point_id, score, payload = UUID(str(point.id)), float(point.score), dict(point.payload or {})
            except (TypeError, ValueError, AttributeError) as error:
                raise HybridQdrantError("hybrid Qdrant search response is invalid") from error
            if not math.isfinite(score):
                raise HybridQdrantError("hybrid Qdrant search score is invalid")
            self._validate_payload(payload, collection_name=collection_name)
            version_value = payload.get("version_id")
            if (
                version_value not in normalized
                or payload.get("resource_id") != normalized[version_value]
                or payload.get("course_ref") != prepared.course_ref
                or (collection_name == HYBRID_STUDENT_COLLECTION
                    and payload.get("owner_user_id") != prepared.owner_user_id)
            ):
                raise HybridQdrantError("hybrid Qdrant search crossed an authorization filter")
            hits.append(HybridRawSearchHit(point_id, score, payload, collection_name, prepared.vector_name))
        if len(prepared.requests) <= 1:
            return hits  # one query: Qdrant's own order, unchanged
        hits.sort(key=lambda hit: (-hit.score, str(hit.id)))
        return hits[:prepared.limit]

    def fetch_authorized_adjacent_chunks(
        self,
        *,
        collection_name: str,
        version_id: UUID,
        resource_id: UUID,
        course_ref: str,
        extraction_manifest_digest: str,
        neighbor_indexes: tuple[int, ...],
        owner_user_id: str | None = None,
        timeout_seconds: int | None = None,
    ) -> list[LibraryAdjacentChunk]:
        """Read the exact manifest-adjacent points of one already-leased version.

        Small-to-big context (M13 T18): a kept source is widened with the chunk
        before and after it in the same immutable extraction.  That needs no
        query vector and no score, so this is one filtered ``scroll``, never a
        similarity search: it can return only the requested chunk indexes of the
        one version, resource, course, manifest and (for a private source)
        owner the caller already authorized.  Every point is re-validated.

        Index dependence (T18 review): ``chunk_index`` and ``resource_id`` have
        no payload index in ``_HYBRID_INDEXES``, so Qdrant narrows by the
        ``version_id`` (and manifest/course) keyword indexes and checks those
        two fields on the points of that one version.  That is bounded by one
        version's chunk count, but it needs Qdrant's strict mode to keep
        ``unindexed_filtering_retrieve`` allowed (the default).  If strict mode
        is ever enabled, this read refuses and every source stays unwidened
        (``*_neighbor_fallback``); add the two indexes in a reviewed,
        additive provisioning change first (``_validate_indexes`` would then
        also need existing collections to gain them).
        """
        self._require_collection(collection_name)
        request = AdjacentRequest(
            version_id=version_id, resource_id=resource_id, course_ref=course_ref,
            extraction_manifest_digest=extraction_manifest_digest, neighbor_indexes=neighbor_indexes,
            owner_user_id=owner_user_id,
        )
        self._check_adjacent_request(request, collection_name=collection_name)
        if timeout_seconds is not None and not 1 <= timeout_seconds <= 120:
            raise HybridQdrantError("hybrid search timeout is invalid")
        conditions = [
            FieldCondition(key="version_id", match=MatchValue(value=str(version_id))),
            FieldCondition(key="resource_id", match=MatchValue(value=str(resource_id))),
            FieldCondition(key="course_ref", match=MatchValue(value=course_ref)),
            FieldCondition(key="index_profile", match=MatchValue(value=HYBRID_INDEX_PROFILE)),
            FieldCondition(key="extraction_manifest_digest", match=MatchValue(value=extraction_manifest_digest)),
            FieldCondition(key="chunk_index", match=MatchAny(any=list(neighbor_indexes))),
        ]
        if collection_name == HYBRID_STUDENT_COLLECTION:
            conditions.append(FieldCondition(key="owner_user_id", match=MatchValue(value=owner_user_id)))
        # One bounded read for both neighbours, so two calls cannot each spend
        # the caller's whole deadline.
        result = self._client.scroll(
            collection_name=collection_name,
            scroll_filter=Filter(must=conditions),
            limit=len(neighbor_indexes),
            with_payload=True,
            with_vectors=False,
            timeout=timeout_seconds,
        )
        points = result[0] if isinstance(result, tuple) else result
        if not isinstance(points, list) or len(points) > len(neighbor_indexes):
            raise HybridQdrantError("hybrid Qdrant adjacent response is invalid")
        seen: set[int] = set()
        chunks = [self._checked_adjacent_point(point, request, collection_name=collection_name, seen=seen)
                  for point in points]
        return sorted(chunks, key=lambda chunk: chunk.payload["chunk_index"])

    def fetch_authorized_adjacent_points(
        self, *, collection_name: str, requests: Sequence[AdjacentRequest], timeout_seconds: int | None = None,
    ) -> list[list[LibraryAdjacentChunk]]:
        """Every seed's neighbours in one ``retrieve`` by deterministic point ID (wave 2.2d).

        A neighbour's ID is ``hybrid_point_id(collection, version, index)``, the
        ID it was written under, so no filter or scroll is needed.  ``retrieve``
        applies no filter; every returned point is therefore re-proved against
        its own request exactly as the filtered scroll path proves it (version,
        resource, course, manifest, index, profile, and owner for a private
        point).  A point that fails any check refuses the whole read.  The
        result has one list per request, in request order, each sorted by
        chunk index; a missing point is simply absent, as with the scroll.
        """

        self._require_collection(collection_name)
        if not isinstance(requests, (list, tuple)) or not requests:
            raise HybridQdrantError("hybrid neighbor requests are invalid")
        if timeout_seconds is not None and not 1 <= timeout_seconds <= 120:
            raise HybridQdrantError("hybrid search timeout is invalid")
        owner_of: dict[str, int] = {}
        for position, request in enumerate(requests):
            if not isinstance(request, AdjacentRequest):
                raise HybridQdrantError("hybrid neighbor requests are invalid")
            self._check_adjacent_request(request, collection_name=collection_name)
            for index in request.neighbor_indexes:
                point_id = str(hybrid_point_id(collection_name=collection_name, version_id=request.version_id,
                                               chunk_index=index))
                if point_id in owner_of:
                    raise HybridQdrantError("hybrid neighbor requests overlap")
                owner_of[point_id] = position
        points = self._client.retrieve(
            collection_name=collection_name, ids=list(owner_of), with_payload=True, with_vectors=False,
            timeout=timeout_seconds,
        )
        if not isinstance(points, list) or len(points) > len(owner_of):
            raise HybridQdrantError("hybrid Qdrant adjacent response is invalid")
        grouped: list[list[LibraryAdjacentChunk]] = [[] for _ in requests]
        seen: list[set[int]] = [set() for _ in requests]
        for point in points:
            position = owner_of.get(str(getattr(point, "id", "")))
            if position is None:
                raise HybridQdrantError("hybrid Qdrant adjacent response is invalid")
            grouped[position].append(self._checked_adjacent_point(
                point, requests[position], collection_name=collection_name, seen=seen[position],
            ))
        return [sorted(chunks, key=lambda chunk: chunk.payload["chunk_index"]) for chunks in grouped]

    @staticmethod
    def _check_adjacent_request(request: AdjacentRequest, *, collection_name: str) -> None:
        if not isinstance(request.course_ref, str) or not request.course_ref:
            raise HybridQdrantError("hybrid search filter is invalid")
        if not isinstance(request.version_id, UUID) or not isinstance(request.resource_id, UUID):
            raise HybridQdrantError("hybrid search filter is invalid")
        digest = request.extraction_manifest_digest
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise HybridQdrantError("hybrid extraction manifest filter is invalid")
        indexes = request.neighbor_indexes
        if (
            not isinstance(indexes, tuple)
            or not indexes
            or len(indexes) > 2
            or any(not isinstance(index, int) or isinstance(index, bool) or index < 0 for index in indexes)
            or len(set(indexes)) != len(indexes)
        ):
            raise HybridQdrantError("hybrid neighbor indexes are invalid")
        if collection_name == HYBRID_STUDENT_COLLECTION:
            if not isinstance(request.owner_user_id, str) or not request.owner_user_id:
                raise HybridQdrantError("hybrid private search requires an owner filter")
        elif request.owner_user_id is not None:
            raise HybridQdrantError("hybrid public search must not carry a private owner filter")

    def _checked_adjacent_point(
        self, point: object, request: AdjacentRequest, *, collection_name: str, seen: set[int],
    ) -> LibraryAdjacentChunk:
        try:
            point_id, payload = UUID(str(point.id)), dict(point.payload or {})  # type: ignore[attr-defined]
        except (TypeError, ValueError, AttributeError) as error:
            raise HybridQdrantError("hybrid Qdrant adjacent response is invalid") from error
        self._validate_payload(payload, collection_name=collection_name)
        index = payload.get("chunk_index")
        if (
            payload.get("version_id") != str(request.version_id)
            or payload.get("resource_id") != str(request.resource_id)
            or payload.get("course_ref") != request.course_ref
            or payload.get("index_profile") != HYBRID_INDEX_PROFILE
            or payload.get("extraction_manifest_digest") != request.extraction_manifest_digest
            or index not in request.neighbor_indexes
            or index in seen
            or (collection_name == HYBRID_STUDENT_COLLECTION and payload.get("owner_user_id") != request.owner_user_id)
        ):
            raise HybridQdrantError("hybrid Qdrant adjacent read crossed an authorization filter")
        seen.add(index)
        return LibraryAdjacentChunk(point_id, payload, collection_name)

    def _search_params(self, vector_name: str, search_profile: str):
        """Resolve explicit search parameters for one named-vector query.

        The dense vector is the only HNSW-backed representation in these
        collections, so it is the only one that carries an ``hnsw_ef`` sweep.
        The sparse representation is an inverted index: ``SearchParams`` would
        have nothing to say about it, and claiming otherwise would imply a
        graph that does not exist.  An unknown representation is refused here,
        before any Qdrant I/O.
        """

        if vector_name == HYBRID_DENSE_VECTOR:
            return self._settings.search_params(search_profile)
        if vector_name == HYBRID_SPARSE_VECTOR:
            return None
        raise HybridQdrantError("hybrid query vector is invalid")

    def _validate_collection(self, name: str) -> None:
        info = self._client.get_collection(name)
        vectors = getattr(getattr(getattr(info, "config", None), "params", None), "vectors", None)
        sparse = getattr(getattr(getattr(info, "config", None), "params", None), "sparse_vectors", None)
        dense = vectors.get(HYBRID_DENSE_VECTOR) if isinstance(vectors, dict) else None
        sparse_config = sparse.get(HYBRID_SPARSE_VECTOR) if isinstance(sparse, dict) else None
        if getattr(dense, "size", None) != VECTOR_SIZE or getattr(dense, "distance", None) != Distance.COSINE or sparse_config is None:
            raise HybridQdrantError("existing hybrid collection has incompatible vector configuration")

    def _validate_indexes(self, name: str, indexes: Mapping[str, PayloadSchemaType]) -> None:
        schema = getattr(self._client.get_collection(name), "payload_schema", None)
        if schema is None:
            raise HybridQdrantError("Qdrant did not return hybrid payload-index metadata")
        for field, expected in indexes.items():
            actual = schema.get(field)
            if getattr(actual, "data_type", actual) != expected:
                raise HybridQdrantError("hybrid Qdrant payload indexes are incomplete or incompatible")

    @staticmethod
    def _validate_dense(values: tuple[float, ...]) -> None:
        if len(values) != VECTOR_SIZE or any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) for value in values):
            raise HybridQdrantError("hybrid dense vectors must be finite 1024-dimensional numbers")

    @staticmethod
    def _validate_sparse(indices: tuple[int, ...], values: tuple[float, ...], *, allow_empty: bool = True) -> None:
        if len(indices) != len(values) or (not allow_empty and not indices):
            raise HybridQdrantError("hybrid sparse vectors are invalid")
        if any(not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= 2**32 - 1 for index in indices):
            raise HybridQdrantError("hybrid sparse indexes are invalid")
        if tuple(sorted(indices)) != indices or len(set(indices)) != len(indices):
            raise HybridQdrantError("hybrid sparse indexes are invalid")
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) < 0 for value in values):
            raise HybridQdrantError("hybrid sparse values are invalid")

    @staticmethod
    def _validate_payload(payload: Mapping[str, object], *, collection_name: str) -> None:
        """Require full physical-collection provenance on writes and reads."""
        if payload.get("index_profile") != HYBRID_INDEX_PROFILE:
            raise HybridQdrantError("hybrid payload profile is invalid")
        if payload.get("embedding_model") != HYBRID_MODEL or payload.get("embedding_model_revision") != HYBRID_MODEL_REVISION:
            raise HybridQdrantError("hybrid payload model provenance is invalid")
        expected_scope = "private" if collection_name == HYBRID_STUDENT_COLLECTION else "public"
        if payload.get("scope") != expected_scope:
            raise HybridQdrantError("hybrid payload scope is incompatible with its collection")
        owner = payload.get("owner_user_id")
        if collection_name == HYBRID_STUDENT_COLLECTION:
            if not isinstance(owner, str) or not owner:
                raise HybridQdrantError("hybrid private payload owner is invalid")
        elif owner is not None:
            raise HybridQdrantError("hybrid public payload must not carry an owner")
        for name in ("resource_id", "version_id"):
            try:
                UUID(str(payload.get(name)))
            except (TypeError, ValueError, AttributeError) as error:
                raise HybridQdrantError(f"hybrid payload {name} is invalid") from error
        for name in ("text_digest", "extraction_manifest_digest"):
            value = payload.get(name)
            if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise HybridQdrantError(f"hybrid payload {name} is invalid")
        course_ref = payload.get("course_ref")
        if not isinstance(course_ref, str) or not course_ref or len(course_ref) > 255:
            raise HybridQdrantError("hybrid payload course is invalid")
        chunk_index = payload.get("chunk_index")
        if not isinstance(chunk_index, int) or isinstance(chunk_index, bool) or chunk_index < 0:
            raise HybridQdrantError("hybrid payload chunk index is invalid")
        page = payload.get("page")
        if page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 0):
            raise HybridQdrantError("hybrid payload page is invalid")
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip() or sha256(text.encode("utf-8")).hexdigest() != payload.get("text_digest"):
            raise HybridQdrantError("hybrid payload text provenance is invalid")
        validate_lms_payload_fields(
            payload, private=collection_name == HYBRID_STUDENT_COLLECTION, error_type=HybridQdrantError,
        )

    @staticmethod
    def _require_collection(name: str) -> None:
        require_known_collection(
            name,
            known=_HYBRID_INDEXES,
            message="unknown hybrid library collection",
            error_type=HybridQdrantError,
        )


def _validate_fusion_hit(hit: HybridRawSearchHit, *, vector_name: str) -> None:
    if hit.vector_name != vector_name or hit.collection_name not in _HYBRID_INDEXES:
        raise HybridQdrantError("hybrid fusion inputs are invalid")
    if not isinstance(hit.score, (int, float)) or isinstance(hit.score, bool) or not math.isfinite(float(hit.score)):
        raise HybridQdrantError("hybrid fusion score is invalid")
    score = float(hit.score)
    if vector_name == HYBRID_DENSE_VECTOR and not -1 <= score <= 1:
        raise HybridQdrantError("hybrid dense fusion score is invalid")
    if vector_name == HYBRID_SPARSE_VECTOR and score < 0:
        raise HybridQdrantError("hybrid sparse fusion score is invalid")
    LibraryHybridQdrantStore._validate_payload(hit.payload, collection_name=hit.collection_name)


def fuse_global_rrf(*, dense_hits: Iterable[HybridRawSearchHit], sparse_hits: Iterable[HybridRawSearchHit], limit: int, k: int = 2) -> list[HybridFusedSearchHit]:
    """Globally rank raw hits across collections, then apply reciprocal rank.

    The raw candidate lists may contain both public and private physical
    collections.  They are sorted once per representation before RRF, avoiding
    a per-collection or per-version rank reset that would over-promote an
    otherwise weak candidate.
    """
    # The durable hybrid-v1 policy uses Qdrant 1.13 reciprocal-rank fusion
    # with zero-based ranks and k=2.  Keeping this fixed also makes a fused
    # rank bounded by one across its two physical representations.
    if not 1 <= limit <= 100 or not isinstance(k, int) or isinstance(k, bool) or k != 2:
        raise HybridQdrantError("hybrid fusion limit is invalid")
    merged: dict[tuple[str, UUID], dict[str, object]] = {}
    for vector_name, raw_hits in ((HYBRID_DENSE_VECTOR, dense_hits), (HYBRID_SPARSE_VECTOR, sparse_hits)):
        hits = list(raw_hits)
        for hit in hits:
            _validate_fusion_hit(hit, vector_name=vector_name)
        ranked = sorted(hits, key=lambda hit: (-hit.score, hit.collection_name, str(hit.id)))
        seen: set[tuple[str, UUID]] = set()
        for rank, hit in enumerate(ranked):
            key = (hit.collection_name, hit.id)
            if key in seen:
                raise HybridQdrantError("hybrid fusion ranking contains duplicate points")
            seen.add(key)
            state = merged.setdefault(key, {"payload": hit.payload, "dense": None, "sparse": None, "rrf": 0.0})
            if state["payload"] != hit.payload:
                raise HybridQdrantError("hybrid fusion payload provenance conflicts")
            state["rrf"] = float(state["rrf"]) + 1.0 / (k + rank)
            state["dense" if vector_name == HYBRID_DENSE_VECTOR else "sparse"] = float(hit.score)
    ordered = sorted(merged.items(), key=lambda item: (-float(item[1]["rrf"]), item[0][0], str(item[0][1])))[:limit]
    fused: list[HybridFusedSearchHit] = []
    for (collection, point_id), state in ordered:
        rrf = float(state["rrf"])
        if not 0 < rrf <= 1 or not math.isfinite(rrf):
            raise HybridQdrantError("hybrid fused rank is invalid")
        fused.append(HybridFusedSearchHit(
            id=point_id,
            payload=state["payload"],
            collection_name=collection,
            dense_score=state["dense"],
            sparse_score=state["sparse"],
            fused_rank_score=rrf,
        ))
    return fused


def fuse_global_weighted(
    *,
    dense_hits: Iterable[HybridRawSearchHit],
    sparse_hits: Iterable[HybridRawSearchHit],
    limit: int,
    dense_weight: float,
    sparse_weight: float,
) -> list[HybridFusedSearchHit]:
    """The BGE-M3 hybrid score: ``dense_weight * s_dense + sparse_weight * s_lex``.

    M3-Embedding (Chen et al., 2024, Eq. 1 and Sec. 4.1) ranks by a weighted
    sum of the raw scores, with ``w_dense=1, w_lex=0.3`` for MIRACL and the
    cross-lingual MKQA.  Lexical (sparse) matching finds few shared terms when
    the query and the passage are in different languages (MKQA Recall@100:
    sparse 45.3 vs dense 75.1), so an equal-vote rank fusion lets weak
    lexical hits push cross-lingual dense hits out.  A point found by one
    representation only scores 0 for the other (a lower bound).  A sum that
    is not positive is no evidence at all and is dropped.
    """

    weights = (dense_weight, sparse_weight)
    if not 1 <= limit <= 100 or any(
        isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0
        for value in weights
    ) or dense_weight + sparse_weight <= 0:
        raise HybridQdrantError("hybrid weighted fusion settings are invalid")
    merged: dict[tuple[str, UUID], dict[str, object]] = {}
    for vector_name, raw_hits in ((HYBRID_DENSE_VECTOR, dense_hits), (HYBRID_SPARSE_VECTOR, sparse_hits)):
        for hit in raw_hits:
            _validate_fusion_hit(hit, vector_name=vector_name)
            key = (hit.collection_name, hit.id)
            state = merged.setdefault(key, {"payload": hit.payload, "dense": None, "sparse": None})
            if state["payload"] != hit.payload:
                raise HybridQdrantError("hybrid fusion payload provenance conflicts")
            field = "dense" if vector_name == HYBRID_DENSE_VECTOR else "sparse"
            if state[field] is not None:
                raise HybridQdrantError("hybrid fusion ranking contains duplicate points")
            state[field] = float(hit.score)

    def score(state: Mapping[str, object]) -> float:
        dense = float(state["dense"]) if state["dense"] is not None else 0.0
        sparse = float(state["sparse"]) if state["sparse"] is not None else 0.0
        return dense_weight * dense + sparse_weight * sparse

    scored = [(score(state), key, state) for key, state in merged.items()]
    ordered = sorted(
        (item for item in scored if item[0] > 0 and math.isfinite(item[0])),
        key=lambda item: (-item[0], item[1][0], str(item[1][1])),
    )[:limit]
    return [
        HybridFusedSearchHit(
            id=point_id, payload=state["payload"], collection_name=collection,
            dense_score=state["dense"], sparse_score=state["sparse"],
            fused_rank_score=value, score_basis="weighted-v1",
        )
        for value, (collection, point_id), state in ordered
    ]


def excluded_page_kinds_from_environment(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The page kinds every library search leaves out (B14), read once at the composition edge."""

    return PageKindSettings.from_environment(environ).excluded_kinds
