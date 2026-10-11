"""Bounded, manifest-fenced adjacent-chunk retrieval for selected sources."""

from __future__ import annotations

from math import ceil, isfinite
from time import monotonic
from typing import Mapping, Sequence
from uuid import UUID

from .management import LibrarySearchCandidate
from .qdrant import (
    LibraryDenseIndexReader,
    LibraryQdrantError,
    LibrarySearchHit,
    STUDENT_COLLECTION,
    UNIVERSITY_COLLECTION,
)


class LibraryManifestNeighbors:
    """Fetch score-bearing adjacent chunks from already leased selections only.

    The dense query vector comes from the immediate preceding search execution.
    This adapter never embeds again, never searches a course broadly, and never
    gives an adjacent chunk a seed's score.  The retrieval context repeats the
    immutable-manifest checks before it can use any returned hit in a prompt.
    """

    def __init__(self, *, qdrant: LibraryDenseIndexReader, deadline_seconds: float = 15.0) -> None:
        if not isinstance(deadline_seconds, (int, float)) or isinstance(deadline_seconds, bool) or not 1 <= float(deadline_seconds) <= 60:
            raise ValueError("library neighbor deadline must be between 1 and 60 seconds")
        self._qdrant = qdrant
        self._deadline_seconds = float(deadline_seconds)

    def adjacent(
        self,
        *,
        seeds: Sequence[LibrarySearchHit],
        candidates: Sequence[LibrarySearchCandidate],
        owner_user_id: str,
        query_vector: tuple[float, ...],
        per_seed_limit: int,
    ) -> list[LibrarySearchHit]:
        if not isinstance(owner_user_id, str) or not owner_user_id:
            raise ValueError("library neighbor owner is invalid")
        if not isinstance(per_seed_limit, int) or isinstance(per_seed_limit, bool) or not 1 <= per_seed_limit <= 2:
            raise ValueError("library neighbor limit is invalid")
        if (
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
        started = monotonic()
        result: list[LibrarySearchHit] = []
        seen: set[UUID] = {seed.id for seed in seeds}
        for seed in seeds:
            candidate, manifest_digest, chunk_index = self._seed_candidate(seed, selected)
            indexes = tuple(index for index in (chunk_index - 1, chunk_index + 1) if index >= 0)[:per_seed_limit]
            if not indexes:
                continue
            remaining = self._deadline_seconds - (monotonic() - started)
            if remaining <= 0:
                raise LibraryQdrantError("library neighbor deadline exceeded")
            if candidate.scope == "private":
                collection_name, candidate_owner = STUDENT_COLLECTION, owner_user_id
            elif candidate.scope == "public":
                collection_name, candidate_owner = UNIVERSITY_COLLECTION, None
            else:
                raise ValueError("library neighbor candidate scope is invalid")
            hits = self._qdrant.search_authorized_adjacent_chunks(
                collection_name=collection_name,
                version_id=candidate.version_id,
                resource_id=candidate.resource_id,
                course_ref=candidate.course_ref,
                extraction_manifest_digest=manifest_digest,
                neighbor_indexes=indexes,
                query_vector=query_vector,
                owner_user_id=candidate_owner,
                timeout_seconds=max(1, min(60, ceil(remaining))),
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
        seed: LibrarySearchHit,
        selected: dict[tuple[UUID, UUID], LibrarySearchCandidate],
    ) -> tuple[LibrarySearchCandidate, str, int]:
        if not isinstance(seed, LibrarySearchHit) or not isinstance(seed.payload, Mapping):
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
