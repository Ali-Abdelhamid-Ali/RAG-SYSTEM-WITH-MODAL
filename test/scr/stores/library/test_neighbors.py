"""Exact authorized-manifest neighbor retrieval contracts (hybrid-v1 only since D1)."""

from __future__ import annotations

from hashlib import sha256
from uuid import uuid4

import pytest

from scr.stores.library.contracts import SearchLease
from scr.stores.library.hybrid_qdrant import (
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridFusedSearchHit,
)
from scr.stores.library.management import LibrarySearchCandidate
from scr.stores.library.neighbors import LibraryManifestNeighbors
from scr.stores.library.qdrant import LibraryAdjacentChunk, LibraryQdrantError


def _candidate(*, scope: str = "private", index_profile: str = "hybrid-v1") -> LibrarySearchCandidate:
    resource_id, version_id = uuid4(), uuid4()
    return LibrarySearchCandidate(
        resource_id=resource_id, version_id=version_id, course_ref="course/a", chapter_ref="chapter/a", scope=scope,
        lease=SearchLease(uuid4(), resource_id, version_id, "lease-holder"), index_profile=index_profile,
    )


def _seed(candidate: LibrarySearchCandidate, *, chunk_index: int) -> HybridFusedSearchHit:
    collection = HYBRID_STUDENT_COLLECTION if candidate.scope == "private" else HYBRID_UNIVERSITY_COLLECTION
    text = f"chunk {chunk_index}"
    return HybridFusedSearchHit(
        id=uuid4(), collection_name=collection, dense_score=0.5, sparse_score=None, fused_rank_score=0.5,
        payload={
            "resource_id": str(candidate.resource_id), "version_id": str(candidate.version_id),
            "course_ref": candidate.course_ref, "chapter_ref": candidate.chapter_ref, "scope": candidate.scope,
            "extraction_manifest_digest": "a" * 64, "chunk_index": chunk_index, "index_profile": "hybrid-v1",
            "text": text, "text_digest": sha256(text.encode()).hexdigest(),
            "owner_user_id": "student-a" if candidate.scope == "private" else None,
        },
    )


class _HybridQdrant:
    def __init__(self, response: list[object]) -> None:
        self.response = response
        self.calls: list[dict[str, object]] = []

    def fetch_authorized_adjacent_chunks(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def test_neighbors_read_the_seeds_own_hybrid_collection_without_a_query_vector() -> None:
    candidate = _candidate()
    seed = _seed(candidate, chunk_index=4)
    previous = LibraryAdjacentChunk(uuid4(), {**seed.payload, "chunk_index": 3}, HYBRID_STUDENT_COLLECTION)
    following = LibraryAdjacentChunk(uuid4(), {**seed.payload, "chunk_index": 5}, HYBRID_STUDENT_COLLECTION)
    hybrid = _HybridQdrant([previous, following])

    result = LibraryManifestNeighbors(hybrid_qdrant=hybrid).adjacent(
        seeds=[seed], candidates=[candidate], owner_user_id="student-a", per_seed_limit=2,
    )

    assert result == [previous, following]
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


def test_public_neighbors_carry_no_owner_filter() -> None:
    candidate = _candidate(scope="public")
    hybrid = _HybridQdrant([])
    LibraryManifestNeighbors(hybrid_qdrant=hybrid).adjacent(
        seeds=[_seed(candidate, chunk_index=0)], candidates=[candidate], owner_user_id="student-a", per_seed_limit=2,
    )
    # Chunk 0 has no chunk before it.
    assert hybrid.calls[0]["collection_name"] == HYBRID_UNIVERSITY_COLLECTION
    assert hybrid.calls[0]["owner_user_id"] is None
    assert hybrid.calls[0]["neighbor_indexes"] == (1,)


def test_a_historical_dense_v1_seed_is_refused_before_any_read() -> None:
    candidate = _candidate(index_profile="dense-v1")
    hybrid = _HybridQdrant([])
    with pytest.raises(ValueError, match="seed profile is invalid"):
        LibraryManifestNeighbors(hybrid_qdrant=hybrid).adjacent(
            seeds=[_seed(candidate, chunk_index=2)], candidates=[candidate], owner_user_id="student-a",
            per_seed_limit=2,
        )
    assert hybrid.calls == []


def test_neighbor_responses_that_are_not_adjacent_chunks_or_too_many_are_refused() -> None:
    candidate = _candidate()
    seed = _seed(candidate, chunk_index=4)
    with pytest.raises(LibraryQdrantError, match="response is invalid"):
        LibraryManifestNeighbors(hybrid_qdrant=_HybridQdrant([seed])).adjacent(
            seeds=[seed], candidates=[candidate], owner_user_id="student-a", per_seed_limit=2,
        )
    chunk = LibraryAdjacentChunk(uuid4(), {**seed.payload, "chunk_index": 3}, HYBRID_STUDENT_COLLECTION)
    with pytest.raises(LibraryQdrantError, match="response is invalid"):
        LibraryManifestNeighbors(hybrid_qdrant=_HybridQdrant([chunk, chunk])).adjacent(
            seeds=[seed], candidates=[candidate], owner_user_id="student-a", per_seed_limit=1,
        )


def test_every_seed_is_proven_before_the_first_read() -> None:
    selected, foreign = _candidate(), _candidate()
    hybrid = _HybridQdrant([])
    with pytest.raises(ValueError, match="authorized candidate"):
        LibraryManifestNeighbors(hybrid_qdrant=hybrid).adjacent(
            seeds=[_seed(selected, chunk_index=1), _seed(foreign, chunk_index=1)],
            candidates=[selected], owner_user_id="student-a", per_seed_limit=2,
        )
    assert hybrid.calls == []


def test_neighbors_fail_closed_after_their_bounded_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = _candidate()
    hybrid = _HybridQdrant([])
    moments = iter((0.0, 2.0))
    monkeypatch.setattr("scr.stores.library.neighbors.monotonic", lambda: next(moments))

    with pytest.raises(LibraryQdrantError, match="deadline"):
        LibraryManifestNeighbors(hybrid_qdrant=hybrid, deadline_seconds=1).adjacent(
            seeds=[_seed(candidate, chunk_index=1)], candidates=[candidate], owner_user_id="student-a",
            per_seed_limit=2,
        )
    assert hybrid.calls == []


def test_the_owner_and_limit_are_validated() -> None:
    candidate = _candidate()
    neighbors = LibraryManifestNeighbors(hybrid_qdrant=_HybridQdrant([]))
    with pytest.raises(ValueError, match="owner is invalid"):
        neighbors.adjacent(seeds=[], candidates=[candidate], owner_user_id="", per_seed_limit=2)
    with pytest.raises(ValueError, match="limit is invalid"):
        neighbors.adjacent(seeds=[], candidates=[candidate], owner_user_id="student-a", per_seed_limit=3)
