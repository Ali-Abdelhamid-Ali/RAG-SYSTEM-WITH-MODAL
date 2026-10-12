"""Exact authorized-manifest neighbor retrieval contracts."""

from __future__ import annotations

from hashlib import sha256
from uuid import uuid4

import pytest

from scr.stores.library.contracts import SearchLease
from scr.stores.library.management import LibrarySearchCandidate
from scr.stores.library.neighbors import LibraryManifestNeighbors
from scr.stores.library.qdrant import LibraryQdrantError, LibrarySearchHit, STUDENT_COLLECTION, VECTOR_SIZE


def _candidate(*, scope: str = "private") -> LibrarySearchCandidate:
    return LibrarySearchCandidate(
        resource_id=uuid4(), version_id=uuid4(), course_ref="course/a", chapter_ref="chapter/a", scope=scope,
        lease=SearchLease(uuid4(), uuid4(), uuid4(), "lease-holder"),
    )


def _hit(candidate: LibrarySearchCandidate, *, chunk_index: int, point_id=None) -> LibrarySearchHit:
    text = f"chunk {chunk_index}"
    return LibrarySearchHit(
        id=point_id or uuid4(), score=0.42 + chunk_index / 100,
        collection_name=STUDENT_COLLECTION,
        payload={
            "resource_id": str(candidate.resource_id), "version_id": str(candidate.version_id),
            "course_ref": candidate.course_ref, "chapter_ref": candidate.chapter_ref, "scope": candidate.scope,
            "extraction_manifest_digest": "a" * 64, "chunk_index": chunk_index,
            "text": text, "text_digest": sha256(text.encode()).hexdigest(), "owner_user_id": "student-a",
        },
    )


class _Qdrant:
    def __init__(self, response: list[LibrarySearchHit]) -> None:
        self.response = response
        self.calls: list[dict[str, object]] = []

    def search_authorized_adjacent_chunks(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def test_neighbors_reuse_the_dense_query_vector_and_keep_actual_qdrant_scores() -> None:
    candidate = _candidate()
    seed = _hit(candidate, chunk_index=1)
    previous, next_chunk = _hit(candidate, chunk_index=0), _hit(candidate, chunk_index=2)
    qdrant = _Qdrant([previous, next_chunk])

    result = LibraryManifestNeighbors(qdrant=qdrant).adjacent(
        seeds=[seed], candidates=[candidate], owner_user_id="student-a",
        query_vector=tuple(0.25 for _ in range(VECTOR_SIZE)), per_seed_limit=2,
    )

    assert result == [previous, next_chunk]
    assert qdrant.calls == [
        {
            "collection_name": STUDENT_COLLECTION,
            "version_id": candidate.version_id,
            "resource_id": candidate.resource_id,
            "course_ref": "course/a",
            "extraction_manifest_digest": "a" * 64,
            "neighbor_indexes": (0, 2),
            "query_vector": tuple(0.25 for _ in range(VECTOR_SIZE)),
            "owner_user_id": "student-a",
            "timeout_seconds": 15,
        }
    ]


def test_neighbors_reject_unselected_seed_before_any_qdrant_query() -> None:
    selected, foreign = _candidate(), _candidate()
    qdrant = _Qdrant([])

    with pytest.raises(ValueError, match="authorized candidate"):
        LibraryManifestNeighbors(qdrant=qdrant).adjacent(
            seeds=[_hit(foreign, chunk_index=1)], candidates=[selected], owner_user_id="student-a",
            query_vector=tuple(0.25 for _ in range(VECTOR_SIZE)), per_seed_limit=2,
        )
    assert qdrant.calls == []


def test_neighbors_fail_closed_after_their_bounded_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _candidate()
    qdrant = _Qdrant([])
    moments = iter((0.0, 2.0))
    monkeypatch.setattr("scr.stores.library.neighbors.monotonic", lambda: next(moments))

    with pytest.raises(LibraryQdrantError, match="deadline"):
        LibraryManifestNeighbors(qdrant=qdrant, deadline_seconds=1).adjacent(
            seeds=[_hit(candidate, chunk_index=1)], candidates=[candidate], owner_user_id="student-a",
            query_vector=tuple(0.25 for _ in range(VECTOR_SIZE)), per_seed_limit=2,
        )
    assert qdrant.calls == []


# M13 T18: hybrid seeds are widened through the hybrid read port, with no
# query vector, and are merged into their seed by the retrieval context.

from scr.stores.library.hybrid_qdrant import (  # noqa: E402
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridFusedSearchHit,
)
from scr.stores.library.qdrant import LibraryAdjacentChunk  # noqa: E402


def _hybrid_candidate(*, scope: str = "private") -> LibrarySearchCandidate:
    resource_id, version_id = uuid4(), uuid4()
    return LibrarySearchCandidate(
        resource_id=resource_id, version_id=version_id, course_ref="course/a", chapter_ref="chapter/a", scope=scope,
        lease=SearchLease(uuid4(), resource_id, version_id, "lease-holder"), index_profile="hybrid-v1",
    )


def _hybrid_seed(candidate: LibrarySearchCandidate, *, chunk_index: int) -> HybridFusedSearchHit:
    collection = HYBRID_STUDENT_COLLECTION if candidate.scope == "private" else HYBRID_UNIVERSITY_COLLECTION
    return HybridFusedSearchHit(
        id=uuid4(), collection_name=collection, dense_score=0.5, sparse_score=None, fused_rank_score=0.5,
        payload={**_hit(candidate, chunk_index=chunk_index).payload, "index_profile": "hybrid-v1",
                 **({} if candidate.scope == "private" else {"owner_user_id": None})},
    )


class _HybridQdrant:
    def __init__(self, response: list[LibraryAdjacentChunk]) -> None:
        self.response = response
        self.calls: list[dict[str, object]] = []

    def fetch_authorized_adjacent_chunks(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def test_hybrid_neighbors_read_the_hybrid_collection_without_a_query_vector() -> None:
    candidate = _hybrid_candidate()
    seed = _hybrid_seed(candidate, chunk_index=4)
    previous = LibraryAdjacentChunk(uuid4(), {**seed.payload, "chunk_index": 3}, HYBRID_STUDENT_COLLECTION)
    following = LibraryAdjacentChunk(uuid4(), {**seed.payload, "chunk_index": 5}, HYBRID_STUDENT_COLLECTION)
    hybrid = _HybridQdrant([previous, following])
    dense = _Qdrant([])

    result = LibraryManifestNeighbors(qdrant=dense, hybrid_qdrant=hybrid).adjacent(
        seeds=[seed], candidates=[candidate], owner_user_id="student-a", query_vector=None, per_seed_limit=2,
    )

    assert result == [previous, following]
    assert dense.calls == []
    assert hybrid.calls == [{
        "collection_name": HYBRID_STUDENT_COLLECTION,
        "version_id": candidate.version_id,
        "resource_id": candidate.resource_id,
        "course_ref": "course/a",
        "extraction_manifest_digest": "a" * 64,
        "neighbor_indexes": (3, 5),
        "owner_user_id": "student-a",
        "timeout_seconds": 15,
    }]


def test_public_hybrid_neighbors_carry_no_owner_filter() -> None:
    candidate = _hybrid_candidate(scope="public")
    hybrid = _HybridQdrant([])
    LibraryManifestNeighbors(qdrant=_Qdrant([]), hybrid_qdrant=hybrid).adjacent(
        seeds=[_hybrid_seed(candidate, chunk_index=0)], candidates=[candidate], owner_user_id="student-a",
        query_vector=None, per_seed_limit=2,
    )
    # Chunk 0 has no chunk before it.
    assert hybrid.calls[0]["collection_name"] == HYBRID_UNIVERSITY_COLLECTION
    assert hybrid.calls[0]["owner_user_id"] is None
    assert hybrid.calls[0]["neighbor_indexes"] == (1,)


def test_hybrid_neighbors_refuse_without_the_hybrid_port_and_dense_ones_without_a_vector() -> None:
    hybrid_candidate = _hybrid_candidate()
    with pytest.raises(ValueError, match="hybrid neighbor lookup is unavailable"):
        LibraryManifestNeighbors(qdrant=_Qdrant([])).adjacent(
            seeds=[_hybrid_seed(hybrid_candidate, chunk_index=2)], candidates=[hybrid_candidate],
            owner_user_id="student-a", query_vector=None, per_seed_limit=2,
        )
    dense_candidate = _candidate()
    dense = _Qdrant([])
    with pytest.raises(ValueError, match="requires the dense query vector"):
        LibraryManifestNeighbors(qdrant=dense).adjacent(
            seeds=[_hit(dense_candidate, chunk_index=2)], candidates=[dense_candidate],
            owner_user_id="student-a", query_vector=None, per_seed_limit=2,
        )
    assert dense.calls == []


def test_hybrid_neighbor_responses_that_are_not_adjacent_chunks_are_refused() -> None:
    candidate = _hybrid_candidate()
    seed = _hybrid_seed(candidate, chunk_index=4)
    with pytest.raises(LibraryQdrantError, match="response is invalid"):
        LibraryManifestNeighbors(qdrant=_Qdrant([]), hybrid_qdrant=_HybridQdrant([seed])).adjacent(
            seeds=[seed], candidates=[candidate], owner_user_id="student-a", query_vector=None, per_seed_limit=2,
        )


def test_every_seed_is_proven_before_the_first_read() -> None:
    selected, foreign = _hybrid_candidate(), _hybrid_candidate()
    hybrid = _HybridQdrant([])
    with pytest.raises(ValueError, match="authorized candidate"):
        LibraryManifestNeighbors(qdrant=_Qdrant([]), hybrid_qdrant=hybrid).adjacent(
            seeds=[_hybrid_seed(selected, chunk_index=1), _hybrid_seed(foreign, chunk_index=1)],
            candidates=[selected], owner_user_id="student-a", query_vector=None, per_seed_limit=2,
        )
    assert hybrid.calls == []
