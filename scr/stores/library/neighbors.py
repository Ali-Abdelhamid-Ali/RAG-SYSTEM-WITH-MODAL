"""Bounded, manifest-fenced adjacent-chunk retrieval for selected sources.

Since M13 T18 the adjacent chunks are *context*, not sources: the retrieval
context merges the chunk before and the chunk after each kept source into that
source's own text and label (small-to-big).  This adapter only fetches them.
"""

from __future__ import annotations

from math import ceil, isfinite
from time import monotonic
from typing import Mapping, Protocol, Sequence
from uuid import UUID

from .management import LibrarySearchCandidate
from .qdrant import (
    LibraryAdjacentChunk,
    LibraryDenseIndexReader,
    LibraryQdrantError,
    LibrarySearchHit,
    STUDENT_COLLECTION,
    UNIVERSITY_COLLECTION,
)


class SearchSeed(Protocol):
    """A kept search hit: a dense ``LibrarySearchHit`` or a hybrid fused hit."""

    id: UUID
    payload: Mapping[str, object]
    collection_name: str


class LibraryHybridAdjacentReader(Protocol):
    """The one hybrid read this adapter needs.

    ``LibraryHybridQdrantStore.fetch_authorized_adjacent_chunks`` satisfies it
    structurally.  It is declared here rather than imported so that this
    module (the ``retrieval`` slice) gains no new edge into the library's
    hybrid store; that store refuses an unknown collection, a private
    collection without its owner, and a public one with an owner.
    """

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


class LibraryManifestNeighbors:
    """Fetch adjacent chunks from already leased selections only.

    A dense seed reuses the dense query vector of the immediately preceding
    search execution (a score-bearing, filtered query).  A hybrid seed needs no
    vector: its neighbours are read with one filtered ``scroll`` of the hybrid
    collection.  This adapter never embeds again, never searches a course
    broadly, and never gives an adjacent chunk a seed's score.  The retrieval
    context repeats the immutable-manifest checks before it can use any
    returned chunk in a prompt.
    """

    def __init__(
        self,
        *,
        qdrant: LibraryDenseIndexReader,
        hybrid_qdrant: LibraryHybridAdjacentReader | None = None,
        deadline_seconds: float = 15.0,
    ) -> None:
        if not isinstance(deadline_seconds, (int, float)) or isinstance(deadline_seconds, bool) or not 1 <= float(deadline_seconds) <= 60:
            raise ValueError("library neighbor deadline must be between 1 and 60 seconds")
        self._qdrant = qdrant
        self._hybrid_qdrant = hybrid_qdrant
        self._deadline_seconds = float(deadline_seconds)

    def adjacent(
        self,
        *,
        seeds: Sequence[SearchSeed],
        candidates: Sequence[LibrarySearchCandidate],
        owner_user_id: str,
        query_vector: tuple[float, ...] | None,
        per_seed_limit: int,
    ) -> list[LibrarySearchHit | LibraryAdjacentChunk]:
        if not isinstance(owner_user_id, str) or not owner_user_id:
            raise ValueError("library neighbor owner is invalid")
        if not isinstance(per_seed_limit, int) or isinstance(per_seed_limit, bool) or not 1 <= per_seed_limit <= 2:
            raise ValueError("library neighbor limit is invalid")
        if query_vector is not None and (
            not isinstance(query_vector, tuple)
            or len(query_vector) != 1024
            or any(
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not isfinite(float(value))
                for value in query_vector
            )
        ):
            raise ValueError("library neighbor query vector is invalid")

        selected = {(candidate.resource_id, candidate.version_id): candidate for candidate in candidates}
        # Prove every seed before the first Qdrant read, so an unselected seed
        # can never follow a partial fetch.
        resolved = [self._seed_candidate(seed, selected) for seed in seeds]
        started = monotonic()
        result: list[LibrarySearchHit | LibraryAdjacentChunk] = []
        seen: set[UUID] = {seed.id for seed in seeds}
        for seed, (candidate, manifest_digest, chunk_index) in zip(seeds, resolved, strict=True):
            indexes = tuple(index for index in (chunk_index - 1, chunk_index + 1) if index >= 0)[:per_seed_limit]
            if not indexes:
                continue
            remaining = self._deadline_seconds - (monotonic() - started)
            if remaining <= 0:
                raise LibraryQdrantError("library neighbor deadline exceeded")
            timeout_seconds = max(1, min(60, ceil(remaining)))
            if candidate.scope == "private":
                candidate_owner: str | None = owner_user_id
            elif candidate.scope == "public":
                candidate_owner = None
            else:
                raise ValueError("library neighbor candidate scope is invalid")
            hits: object
            # A dense seed is a ``LibrarySearchHit`` of a dense-v1 version;
            # anything else must be a hybrid seed, read from the hybrid
            # collection its own search already proved it came from.
            if isinstance(seed, LibrarySearchHit) != (candidate.index_profile == "dense-v1"):
                raise ValueError("library neighbor seed profile is invalid")
            if not isinstance(seed, LibrarySearchHit):
                if self._hybrid_qdrant is None:
                    raise ValueError("library hybrid neighbor lookup is unavailable")
                hits = self._hybrid_qdrant.fetch_authorized_adjacent_chunks(
                    collection_name=seed.collection_name,
                    version_id=candidate.version_id,
                    resource_id=candidate.resource_id,
                    course_ref=candidate.course_ref,
                    extraction_manifest_digest=manifest_digest,
                    neighbor_indexes=indexes,
                    owner_user_id=candidate_owner,
                    timeout_seconds=timeout_seconds,
                )
                if not isinstance(hits, list) or any(not isinstance(hit, LibraryAdjacentChunk) for hit in hits):
                    raise LibraryQdrantError("library neighbor response is invalid")
            else:
                if query_vector is None:
                    raise ValueError("library dense neighbor lookup requires the dense query vector")
                hits = self._qdrant.search_authorized_adjacent_chunks(
                    collection_name=STUDENT_COLLECTION if candidate.scope == "private" else UNIVERSITY_COLLECTION,
                    version_id=candidate.version_id,
                    resource_id=candidate.resource_id,
                    course_ref=candidate.course_ref,
                    extraction_manifest_digest=manifest_digest,
                    neighbor_indexes=indexes,
                    query_vector=query_vector,
                    owner_user_id=candidate_owner,
                    timeout_seconds=timeout_seconds,
                )
            if not isinstance(hits, list) or len(hits) > len(indexes):
                raise LibraryQdrantError("library neighbor response is invalid")
            for hit in hits:
                if hit.id not in seen:
                    seen.add(hit.id)
                    result.append(hit)
        if monotonic() - started > self._deadline_seconds:
            raise LibraryQdrantError("library neighbor deadline exceeded")
        return result

    @staticmethod
    def _seed_candidate(
        seed: SearchSeed,
        selected: dict[tuple[UUID, UUID], LibrarySearchCandidate],
    ) -> tuple[LibrarySearchCandidate, str, int]:
        if (
            not isinstance(getattr(seed, "id", None), UUID)
            or not isinstance(getattr(seed, "payload", None), Mapping)
            or not isinstance(getattr(seed, "collection_name", None), str)
        ):
            raise ValueError("library neighbor seed is invalid")
        payload = seed.payload
        try:
            resource_id = UUID(str(payload["resource_id"]))
            version_id = UUID(str(payload["version_id"]))
            manifest_digest = payload["extraction_manifest_digest"]
            chunk_index = payload["chunk_index"]
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("library neighbor seed provenance is invalid") from error
        candidate = selected.get((resource_id, version_id))
        if (
            candidate is None
            or payload.get("course_ref") != candidate.course_ref
            or payload.get("chapter_ref") != candidate.chapter_ref
            or payload.get("scope") != candidate.scope
            or not isinstance(manifest_digest, str)
            or len(manifest_digest) != 64
            or any(character not in "0123456789abcdef" for character in manifest_digest)
            or not isinstance(chunk_index, int)
            or isinstance(chunk_index, bool)
            or chunk_index < 0
        ):
            raise ValueError("library neighbor seed is not an authorized candidate")
        return candidate, manifest_digest, chunk_index
