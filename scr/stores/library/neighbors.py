"""Bounded, manifest-fenced adjacent-chunk retrieval for selected sources.

Since M13 T18 the adjacent chunks are *context*, not sources: the retrieval
context merges the chunk before and the chunk after each kept source into that
source's own text and label (small-to-big).  This adapter only fetches them.
"""

from __future__ import annotations

from math import ceil
from time import monotonic
from typing import Mapping, Protocol, Sequence
from uuid import UUID

from .management import LibrarySearchCandidate
from .qdrant import AdjacentRequest, LibraryAdjacentChunk, LibraryQdrantError


class SearchSeed(Protocol):
    """A kept hybrid fused search hit."""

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

    def fetch_authorized_adjacent_points(
        self, *, collection_name: str, requests: Sequence[AdjacentRequest], timeout_seconds: int | None = None,
    ) -> list[list[LibraryAdjacentChunk]]: ...


class LibraryManifestNeighbors:
    """Fetch adjacent chunks from already leased selections only.

    A seed's neighbours are read with one filtered ``scroll`` of the hybrid
    collection its own search proved it came from; no vector is needed.  This
    adapter never embeds, never searches a course broadly, and never gives an adjacent chunk a seed's score.  The retrieval
    context repeats the immutable-manifest checks before it can use any
    returned chunk in a prompt.
    """

    def __init__(
        self,
        *,
        hybrid_qdrant: LibraryHybridAdjacentReader,
        deadline_seconds: float = 15.0,
        batched: bool = False,
    ) -> None:
        """``batched`` (``RAVEN_LIBRARY_NEIGHBOR_BATCHED``, plan 2026-11-11 wave
        2.2d) reads every seed's neighbours with one ID ``retrieve`` per
        collection instead of one filtered ``scroll`` per seed; ``False`` is
        the old read.  Both return the same chunks in the same order."""
        if not isinstance(deadline_seconds, (int, float)) or isinstance(deadline_seconds, bool) or not 1 <= float(deadline_seconds) <= 60:
            raise ValueError("library neighbor deadline must be between 1 and 60 seconds")
        self._hybrid_qdrant = hybrid_qdrant
        self._deadline_seconds = float(deadline_seconds)
        self._batched = bool(batched)

    def adjacent(
        self,
        *,
        seeds: Sequence[SearchSeed],
        candidates: Sequence[LibrarySearchCandidate],
        owner_user_id: str,
        per_seed_limit: int,
    ) -> list[LibraryAdjacentChunk]:
        if not isinstance(owner_user_id, str) or not owner_user_id:
            raise ValueError("library neighbor owner is invalid")
        if not isinstance(per_seed_limit, int) or isinstance(per_seed_limit, bool) or not 1 <= per_seed_limit <= 2:
            raise ValueError("library neighbor limit is invalid")

        selected = {(candidate.resource_id, candidate.version_id): candidate for candidate in candidates}
        # Prove every seed before the first Qdrant read, so an unselected seed
        # can never follow a partial fetch.
        resolved = [self._seed_candidate(seed, selected) for seed in seeds]
        started = monotonic()
        plans: list[tuple[str, AdjacentRequest]] = []
        for seed, (candidate, manifest_digest, chunk_index) in zip(seeds, resolved, strict=True):
            indexes = tuple(index for index in (chunk_index - 1, chunk_index + 1) if index >= 0)[:per_seed_limit]
            if not indexes:
                continue
            if candidate.scope == "private":
                candidate_owner: str | None = owner_user_id
            elif candidate.scope == "public":
                candidate_owner = None
            else:
                raise ValueError("library neighbor candidate scope is invalid")
            if candidate.index_profile != "hybrid-v1":
                raise ValueError("library neighbor seed profile is invalid")
            plans.append((seed.collection_name, AdjacentRequest(
                version_id=candidate.version_id, resource_id=candidate.resource_id, course_ref=candidate.course_ref,
                extraction_manifest_digest=manifest_digest, neighbor_indexes=indexes, owner_user_id=candidate_owner,
            )))
        per_seed = self._read_batched(plans, started) if self._batched else self._read_each(plans, started)
        result: list[LibraryAdjacentChunk] = []
        seen: set[UUID] = {seed.id for seed in seeds}
        for (_, request), hits in zip(plans, per_seed, strict=True):
            if (
                not isinstance(hits, list)
                or len(hits) > len(request.neighbor_indexes)
                or any(not isinstance(hit, LibraryAdjacentChunk) for hit in hits)
            ):
                raise LibraryQdrantError("library neighbor response is invalid")
            for hit in hits:
                if hit.id not in seen:
                    seen.add(hit.id)
                    result.append(hit)
        if monotonic() - started > self._deadline_seconds:
            raise LibraryQdrantError("library neighbor deadline exceeded")
        return result

    def _timeout(self, started: float) -> int:
        remaining = self._deadline_seconds - (monotonic() - started)
        if remaining <= 0:
            raise LibraryQdrantError("library neighbor deadline exceeded")
        return max(1, min(60, ceil(remaining)))

    def _read_each(self, plans: list[tuple[str, AdjacentRequest]], started: float) -> list[object]:
        return [
            self._hybrid_qdrant.fetch_authorized_adjacent_chunks(
                collection_name=collection, version_id=request.version_id, resource_id=request.resource_id,
                course_ref=request.course_ref, extraction_manifest_digest=request.extraction_manifest_digest,
                neighbor_indexes=request.neighbor_indexes, owner_user_id=request.owner_user_id,
                timeout_seconds=self._timeout(started),
            )
            for collection, request in plans
        ]

    def _read_batched(self, plans: list[tuple[str, AdjacentRequest]], started: float) -> list[object]:
        """One ID read per collection; results go back to their seeds in order.

        Two seeds of one version can share a neighbour (seeds 3 and 5 both
        border 4); the store refuses overlapping IDs, so a shared index is
        asked once, by the first seed, and the later seed's duplicate is
        dropped by the caller's ``seen`` set exactly as in the old read.
        """

        out: list[object] = [[] for _ in plans]
        by_collection: dict[str, list[int]] = {}
        for position, (collection, _) in enumerate(plans):
            by_collection.setdefault(collection, []).append(position)
        for collection, positions in by_collection.items():
            asked: set[tuple[UUID, int]] = set()
            requests: list[AdjacentRequest] = []
            owners: list[int] = []
            for position in positions:
                request = plans[position][1]
                fresh = tuple(i for i in request.neighbor_indexes if (request.version_id, i) not in asked)
                asked.update((request.version_id, i) for i in fresh)
                if fresh:
                    requests.append(AdjacentRequest(
                        version_id=request.version_id, resource_id=request.resource_id,
                        course_ref=request.course_ref, extraction_manifest_digest=request.extraction_manifest_digest,
                        neighbor_indexes=fresh, owner_user_id=request.owner_user_id,
                    ))
                    owners.append(position)
            if not requests:
                continue
            grouped = self._hybrid_qdrant.fetch_authorized_adjacent_points(
                collection_name=collection, requests=requests, timeout_seconds=self._timeout(started),
            )
            if not isinstance(grouped, list) or len(grouped) != len(requests):
                raise LibraryQdrantError("library neighbor response is invalid")
            for position, hits in zip(owners, grouped, strict=True):
                out[position] = hits
        return out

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
