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
