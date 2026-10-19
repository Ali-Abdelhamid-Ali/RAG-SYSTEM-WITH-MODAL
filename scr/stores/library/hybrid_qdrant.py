"""Retired hybrid Qdrant adapter; runtime search, scroll and writes refuse.
V2 dense/sparse/neighbor operations use QdrantBoundary. Pure RRF helpers remain.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from hashlib import sha256
from typing import Iterable, Mapping, Protocol
from uuid import UUID

from qdrant_client import QdrantClient
from qdrant_client.models import (
    PayloadSchemaType,
)

from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as HYBRID_MODEL_REVISION
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import HYBRID_MODEL

from .qdrant import (
    SEARCH_PROFILE_LIVE,
    VECTOR_SIZE,
    LibraryAdjacentChunk,
    LibraryQdrantError,
    close_library_qdrant_client,
    library_search_params,
    require_known_collection,
    validate_lms_payload_fields,
)

HYBRID_UNIVERSITY_COLLECTION = "university_materials_hybrid_v1"
HYBRID_STUDENT_COLLECTION = "student_materials_hybrid_v1"
HYBRID_DENSE_VECTOR = "dense"
HYBRID_SPARSE_VECTOR = "sparse"
HYBRID_INDEX_PROFILE = "hybrid-v1"
MAX_HYBRID_UPSERT_POINTS = 16

_HYBRID_INDEXES: dict[str, dict[str, PayloadSchemaType]] = {
    # ``lesson_ref`` and ``component``: payload version 2 (M13); public only,
    # like the dense store's (see ``qdrant._COLLECTION_INDEXES``).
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


@dataclass(frozen=True, slots=True)
class HybridFusedSearchHit:
    """A global RRF ordering while retaining each raw vector score separately."""

    id: UUID
    payload: Mapping[str, object]
    collection_name: str
    dense_score: float | None
    sparse_score: float | None
    fused_rank_score: float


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
    ) -> list[HybridRawSearchHit]: ...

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


class LibraryHybridQdrantStore:
    """Provision and operate only versioned hybrid collections.

    Collection provisioning never recreates an existing collection.  Readback
    validates complete payload provenance; vectors are deliberately omitted
    from readback to avoid copying model output into logs or memory twice.
    """

    def __init__(self, *, url: str | None = None, api_key: str | None = None, client: QdrantClient | None = None) -> None:
        # Retained for import compatibility only; never resolve ambient credentials.
        del url, api_key  # Retired credentials are never resolved or used.
        self._client = client

    def close(self) -> None:
        close_library_qdrant_client(self._client)

    def provision(self) -> None:
        raise HybridQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def verify_ready(self) -> None:
        raise HybridQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def upsert_verified(self, *, collection_name: str, points: Iterable[HybridLibraryVectorPoint], heartbeat=None) -> None:
        del collection_name, points, heartbeat  # Legacy inputs never reach an I/O boundary.
        raise HybridQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def delete_version(self, *, collection_name: str, version_id: UUID) -> None:
        del collection_name, version_id  # Legacy inputs never reach an I/O boundary.
        raise HybridQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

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
        del collection_name, vector_name, version_id, course_ref, limit, dense_query, sparse_indices, sparse_values, owner_user_id, timeout_seconds, search_profile  # Legacy inputs never reach an I/O boundary.
        raise HybridQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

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
    ) -> list[HybridRawSearchHit]:
        del collection_name, vector_name, authorized_versions, course_ref, limit, dense_query, sparse_indices, sparse_values, owner_user_id, timeout_seconds, search_profile  # Legacy inputs never reach an I/O boundary.
        raise HybridQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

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
        del collection_name, version_id, resource_id, course_ref, extraction_manifest_digest, neighbor_indexes, owner_user_id, timeout_seconds  # Legacy inputs never reach an I/O boundary.
        raise HybridQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    @staticmethod
    def _search_params(vector_name: str, search_profile: str):
        """Resolve explicit search parameters for one named-vector query.

        The dense vector is the only HNSW-backed representation in these
        collections, so it is the only one that carries an ``hnsw_ef`` sweep.
        The sparse representation is an inverted index: ``SearchParams`` would
        have nothing to say about it, and claiming otherwise would imply a
        graph that does not exist.  An unknown representation is refused here,
        before any Qdrant I/O.
        """

        if vector_name == HYBRID_DENSE_VECTOR:
            return library_search_params(search_profile)
        if vector_name == HYBRID_SPARSE_VECTOR:
            return None
        raise HybridQdrantError("hybrid query vector is invalid")

    def _validate_collection(self, name: str) -> None:
        del name  # Legacy inputs never reach an I/O boundary.
        raise HybridQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def _validate_indexes(self, name: str, indexes: Mapping[str, PayloadSchemaType]) -> None:
        del name, indexes  # Legacy inputs never reach an I/O boundary.
        raise HybridQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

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
