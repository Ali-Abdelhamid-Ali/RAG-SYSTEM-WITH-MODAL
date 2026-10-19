"""Retired version/course-only Qdrant adapter. All runtime I/O is refused.
Use QdrantBoundary with complete contract tuples; tuning helpers remain for offline tools.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping, Protocol
from uuid import UUID

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    HnswConfigDiff,
    OptimizersConfigDiff,
    PayloadSchemaType,
    QuantizationSearchParams,
    ScalarQuantization,
    ScalarQuantizationConfig,
    ScalarType,
    SearchParams,
    SparseIndexParams,
    SparseVectorParams,
    VectorParams,
)

from scr.helper import _integer
from scr.shared.env_flags import strict_environment_boolean

from .contracts import LMS_RESOURCE_COMPONENTS

VECTOR_SIZE = 1024
MAX_QDRANT_UPSERT_POINTS = 64
UNIVERSITY_COLLECTION = "university_materials"
STUDENT_COLLECTION = "student_materials"

# Every field this module or ``hybrid_qdrant`` puts inside a ``FieldCondition``
# is indexed.  An unindexed filter field makes Qdrant fall back to a payload
# scan whose cost grows linearly with the collection, which for the private
# ``owner_user_id`` fence would mean student-data filtering slowing down as the
# library grows.  ``resource_id``, ``extraction_manifest_digest`` and
# ``chunk_index`` are filtered by ``search_authorized_adjacent_chunks`` and
# were previously missing here.
#
# ``chapter_ref`` is indexed but never filtered at the Qdrant boundary:
# chapter fencing happens in SQL and is re-checked against the returned
# payload in ``neighbors.py``.  It is left in place deliberately — dropping an
# existing payload index would require ``provision`` to issue a destructive
# ``delete_payload_index`` on every worker startup — but it is listed in the
# P13 audit as the one index that buys nothing.
#
# ``lesson_ref`` and ``component`` (payload version 2, M13) are indexed on the
# university collection only: LMS content is public, and a private upload
# never carries either.  ``provision`` adds them to an existing collection
# (it creates only what is absent), so the one-shot
# ``raven-library-qdrant-init`` must run before an API whose ``verify_ready``
# requires them.  No filter uses them yet; they exist so the lesson/component
# filters that follow (T15/T20) are index-driven from their first query.
_COLLECTION_INDEXES: dict[str, dict[str, PayloadSchemaType]] = {
    UNIVERSITY_COLLECTION: {
        "version_id": PayloadSchemaType.KEYWORD,
        "course_ref": PayloadSchemaType.KEYWORD,
        "chapter_ref": PayloadSchemaType.KEYWORD,
        "resource_id": PayloadSchemaType.KEYWORD,
        "extraction_manifest_digest": PayloadSchemaType.KEYWORD,
        "chunk_index": PayloadSchemaType.INTEGER,
        "lesson_ref": PayloadSchemaType.KEYWORD,
        "component": PayloadSchemaType.KEYWORD,
    },
    STUDENT_COLLECTION: {
        "version_id": PayloadSchemaType.KEYWORD,
        "owner_user_id": PayloadSchemaType.KEYWORD,
        "course_ref": PayloadSchemaType.KEYWORD,
        "chapter_ref": PayloadSchemaType.KEYWORD,
        "resource_id": PayloadSchemaType.KEYWORD,
        "extraction_manifest_digest": PayloadSchemaType.KEYWORD,
        "chunk_index": PayloadSchemaType.INTEGER,
    },
}


# ---------------------------------------------------------------------------
# Physical index tuning.  One source per value, shared by both library stores.
# ---------------------------------------------------------------------------
#
# ``m=16`` and ``ef_construct=100`` are *the current Qdrant server defaults*.
# Writing them here does not change retrieval behaviour or performance; it
# converts an implicit default into an explicit, tested contract so a Qdrant
# upgrade cannot silently move the graph shape under an already-indexed
# library.  Only the sweep profiles, the segment count and quantization below
# change behaviour relative to today.
#
# ``full_scan_threshold`` is also pinned at the server default.  It matters
# more than it looks: every library query is fenced to one (or a few)
# ``version_id`` values, so Qdrant's filter-cardinality estimate frequently
# falls under this threshold and it answers with an exact, payload-index-driven
# scan instead of walking the HNSW graph.  On that branch ``hnsw_ef`` is not
# consulted at all, which is why the sweep values below are deliberately
# modest rather than large.
LIBRARY_HNSW_M = _integer("RAVEN_LIBRARY_QDRANT_HNSW_M", 16, minimum=4)
LIBRARY_HNSW_EF_CONSTRUCT = _integer("RAVEN_LIBRARY_QDRANT_HNSW_EF_CONSTRUCT", 100, minimum=4)
LIBRARY_HNSW_FULL_SCAN_THRESHOLD_KB = _integer(
    "RAVEN_LIBRARY_QDRANT_FULL_SCAN_THRESHOLD_KB", 10_000
)

# Segment count and the indexing threshold govern insert latency and peak
# memory during bulk indexing.  Qdrant's default segment number is "one per
# CPU", so the same library costs a different amount of resident memory
# depending on the host it happens to land on — and worse, it interacts badly
# with ``indexing_threshold``: a collection split across many segments can
# leave every segment under the threshold, in which case Qdrant builds *no*
# HNSW graph at all and brute-forces every query.
#
# Measured on an isolated Qdrant v1.13.6 with 20 000 random 1024-dim cosine
# vectors (synthetic vectors, no embedding calls):
#   * defaults: 8 segments, ``indexed_vectors_count == 0`` (no graph built),
#     +86.5 MB resident.
#   * ``default_segment_number=2``: 2 segments, all 20 000 vectors indexed,
#     +44.1 MB resident — a 49% reduction, because crossing the indexing
#     threshold converts the segments to immutable mmap-backed ones instead of
#     holding every vector in the heap.
# Query latency was flat across both (p50 ~1.6–2.0 ms), so this is a memory
# and indexing-correctness change, not a measured latency win.
LIBRARY_QDRANT_SEGMENTS = _integer("RAVEN_LIBRARY_QDRANT_SEGMENTS", 2)
LIBRARY_QDRANT_INDEXING_THRESHOLD_KB = _integer(
    "RAVEN_LIBRARY_QDRANT_INDEXING_THRESHOLD_KB", 20_000, minimum=0
)

# Search-time ``hnsw_ef``, one calibrated value per retrieval path.  Before
# P13 no call site set ``SearchParams`` at all, so every path silently
# inherited one server default and the recall/latency trade-off was not a
# decision anybody had made.
SEARCH_PROFILE_LIVE = "live"
SEARCH_PROFILE_RECALL = "recall"
SEARCH_PROFILE_NEIGHBOR = "neighbor"

#: Student-facing ranked retrieval.  Measured on an isolated Qdrant with 20k
#: 1024-dim vectors: recall rose monotonically with ``hnsw_ef`` across 32→256
#: while p50 latency stayed flat inside run-to-run noise (1.6–2.5 ms), and the
#: implicit server default placed between 64 and 128.  So the explicit value
#: is set *above* the implicit default, not below it: a cheaper sweep would
#: have traded recall the reranker depends on for latency that is not actually
#: ef-bound at this scale.
LIBRARY_LIVE_HNSW_EF = _integer("RAVEN_LIBRARY_QDRANT_SEARCH_HNSW_EF", 128, minimum=4)
#: Offline evaluation, which must not under-report recall because of a
#: latency-tuned sweep.  Requested by exactly one caller:
#: ``evaluation_runtime.EVALUATION_SEARCH_PROFILE`` names ``recall`` on every
#: ``NativeLibraryContextAssembler.prepare`` call the isolated evaluation
#: runtime makes, which reaches the dense query through
#: ``RetrievalPolicy.search_profile``.  It is named *per call* rather than
#: pinned at a call site because ``compose_native_library_context`` builds
#: one pipeline pair that the student chat job runner and the evaluation
#: entrypoints share, so pinning a site would widen every student search.
#: No student-facing path names it; that is a tested property at the pipeline
#: seam, at the assembler and at the entrypoint.
LIBRARY_RECALL_HNSW_EF = _integer("RAVEN_LIBRARY_QDRANT_RECALL_HNSW_EF", 256, minimum=4)


def library_scalar_quantization_enabled() -> bool:
    """Whether new library collections are created with int8 quantization.

    Default-off, and the measurement is the reason rather than caution.  With
    20 000 random 1024-dim vectors on an isolated Qdrant v1.13.6, int8 scalar
    quantization with ``always_ram`` plus ``on_disk`` originals used *more*
    resident memory than the plain two-segment configuration (+54.3 MB vs
    +44.1 MB) and raised p50 query latency with rescoring enabled (~2.3–2.9 ms
    vs ~1.6–2.0 ms).  At that scale the mmap-backed originals already cost
    little, so pinning a quantized copy in RAM is pure overhead.  The 4x
    reduction quantization promises only pays once the original vectors
    dominate resident memory, which this corpus size does not reach — so it
    stays available behind one flag, to be re-measured at production scale
    rather than enabled on faith.
    """

    return strict_environment_boolean("RAVEN_LIBRARY_QDRANT_SCALAR_QUANTIZATION", default=False)


def library_hnsw_config() -> HnswConfigDiff:
    """The one dense-graph shape both library collections are created with."""

    return HnswConfigDiff(
        m=LIBRARY_HNSW_M,
        ef_construct=LIBRARY_HNSW_EF_CONSTRUCT,
        full_scan_threshold=LIBRARY_HNSW_FULL_SCAN_THRESHOLD_KB,
    )


def library_optimizers_config() -> OptimizersConfigDiff:
    """The one optimizer shape both library collections are created with."""

    return OptimizersConfigDiff(
        default_segment_number=LIBRARY_QDRANT_SEGMENTS,
        indexing_threshold=LIBRARY_QDRANT_INDEXING_THRESHOLD_KB,
    )


def library_quantization_config() -> ScalarQuantization | None:
    """int8 scalar quantization for 1024-dim cosine vectors, or ``None``.

    ``always_ram`` keeps the 4x-smaller quantized vectors resident while the
    originals may page out, which is where the memory reduction comes from.
    Rescoring against the original vectors is requested at search time, so the
    returned ordering is recovered rather than left quantized.
    """

    if not library_scalar_quantization_enabled():
        return None
    return ScalarQuantization(
        scalar=ScalarQuantizationConfig(type=ScalarType.INT8, quantile=0.99, always_ram=True)
    )


def library_dense_vector_params() -> VectorParams:
    """Dense params for one named *or* unnamed library vector.

    Both stores build their dense configuration here.  In the hybrid
    collection the dense settings must be attached to the ``dense`` named
    vector: ``hnsw_config`` passed at collection level is silently ignored for
    named vectors, which is how a tuning change can look applied and do
    nothing.
    """

    return VectorParams(
        size=VECTOR_SIZE,
        distance=Distance.COSINE,
        hnsw_config=library_hnsw_config(),
        quantization_config=library_quantization_config(),
    )


def library_sparse_index_on_disk() -> bool:
    """Whether the hybrid sparse inverted index is kept on disk.

    The sparse index is an inverted index with no HNSW graph at all, so
    ``m``/``ef_construct``/``hnsw_ef`` have no meaning for it.  Residency is
    its only resource lever, and in-memory stays the default because it was
    measured, not inherited: with 20 000 points carrying 150 sparse weights
    each (~3M postings), moving the index to disk left resident memory
    essentially unchanged (203.9 MB vs 215.1 MB absolute, inside the noise of
    differing container baselines) while roughly halving sparse query speed
    (p50 2.19 ms vs 1.40 ms).  That measurement does not extend to a
    multi-million-chunk library, where the posting lists would dominate; the
    flag exists so that decision can be revisited with numbers from that
    scale rather than by editing code.
    """

    return strict_environment_boolean("RAVEN_LIBRARY_QDRANT_SPARSE_ON_DISK", default=False)


def library_sparse_vector_params() -> SparseVectorParams:
    """The one sparse index shape the hybrid collections are created with."""

    return SparseVectorParams(index=SparseIndexParams(on_disk=library_sparse_index_on_disk()))


def library_hnsw_ef(profile: str) -> int:
    """Resolve one retrieval path's sweep width from its single source.

    The neighbor path shares the live value rather than inventing a third
    number: it runs exactly (below), so its sweep width only matters if that
    ever changes, and then it should behave like the live path.
    """

    if profile in (SEARCH_PROFILE_LIVE, SEARCH_PROFILE_NEIGHBOR):
        return LIBRARY_LIVE_HNSW_EF
    if profile == SEARCH_PROFILE_RECALL:
        return LIBRARY_RECALL_HNSW_EF
    raise LibraryQdrantError("library search profile is unknown")


def library_search_params(profile: str) -> SearchParams:
    """Explicit search parameters for one dense retrieval path.

    Adjacent-chunk expansion is searched exactly.  Its filter pins one
    version, one resource, one extraction manifest and at most two literal
    ``chunk_index`` values, so the result set is fully determined before any
    scoring happens: approximation there could only fail to return points the
    caller has already authorized, for no gain over scoring two vectors.

    Sparse vectors are served by an inverted index and have no HNSW graph, so
    callers must not pass sparse queries through here.
    """

    quantization = (
        QuantizationSearchParams(ignore=False, rescore=True, oversampling=2.0)
        if library_scalar_quantization_enabled()
        else None
    )
    return SearchParams(
        hnsw_ef=library_hnsw_ef(profile),
        exact=profile == SEARCH_PROFILE_NEIGHBOR,
        quantization=quantization,
    )


class LibraryQdrantError(RuntimeError):
    """A safe storage failure; callers map it to a fenced retry or a hard failure."""


def build_library_qdrant_client(
    *,
    url: str | None = None,
    api_key: str | None = None,
    error_type: type[LibraryQdrantError] = LibraryQdrantError,
) -> QdrantClient:
    del url, api_key, error_type  # Legacy inputs never reach an I/O boundary.
    raise LibraryQdrantError("legacy_index_retired: use_explicit_read_or_mediated_write_boundary")


def close_library_qdrant_client(client: object) -> None:
    """Release a store-owned client transport; injected fakes may lack close."""

    close = getattr(client, "close", None)
    if callable(close):
        close()


# Payload-version-2 LMS fields: each is absent (version 1), ``None``, or a
# bounded non-blank string.  The titles are display text only.
_LMS_PAYLOAD_LIMITS: dict[str, int] = {
    "lesson_ref": 255,
    "component": 24,
    "resource_title": 512,
    "lesson_title": 512,
    "course_title": 512,
}


# LMS content is public: a private upload's point never names a lesson, a
# component or a resource title (``core.get_claimed_index_context``).
_PUBLIC_ONLY_LMS_PAYLOAD_FIELDS = ("lesson_ref", "component", "resource_title", "lesson_title")


def validate_lms_payload_fields(
    payload: Mapping[str, object],
    *,
    private: bool = False,
    error_type: type[LibraryQdrantError] | None = None,
) -> None:
    """Refuse a malformed LMS field; a version-1 point simply lacks them.

    ``component`` must be one of the closed ``LMS_RESOURCE_COMPONENTS`` the
    database CHECK holds.  A point is private when its collection is a student
    collection (``private``) or its payload says ``scope == "private"``.
    """

    error = error_type or LibraryQdrantError
    for name, limit in _LMS_PAYLOAD_LIMITS.items():
        value = payload.get(name)
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > limit):
            raise error(f"library payload {name} is invalid")
    component = payload.get("component")
    if component is not None and component not in LMS_RESOURCE_COMPONENTS:
        raise error("library payload component is invalid")
    if private or payload.get("scope") == "private":
        for name in _PUBLIC_ONLY_LMS_PAYLOAD_FIELDS:
            if payload.get(name) is not None:
                raise error(f"library private payload must not carry {name}")


def require_known_collection(
    collection_name: str,
    *,
    known: Mapping[str, object],
    message: str,
    error_type: type[LibraryQdrantError] = LibraryQdrantError,
) -> None:
    """Reject any collection name outside a store's own physical registry.

    This is a pure name check only.  It never contacts Qdrant and never
    provisions anything, so it cannot give a caller provisioning behaviour it
    intentionally lacks.
    """

    if collection_name not in known:
        raise error_type(message)


@dataclass(frozen=True, slots=True)
class LibraryVectorPoint:
    """One deterministic library chunk, ready for Qdrant upsert."""

    id: UUID
    vector: tuple[float, ...]
    payload: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class LibrarySearchHit:
    """A pre-authorized Qdrant candidate with its physical storage provenance."""

    id: UUID
    score: float
    payload: Mapping[str, object]
    # Keep a default for existing pure retrieval fixtures; store responses
    # always supply the actual isolated collection name.
    collection_name: str = ""


@dataclass(frozen=True, slots=True)
class LibraryAdjacentChunk:
    """One manifest-adjacent physical chunk fetched to widen a kept source.

    It deliberately carries no score: an adjacent chunk is context merged into
    the text of the source it borders (small-to-big, M13 T18), never a ranked
    candidate of its own.  The retrieval context re-proves its payload against
    the already-authorized seed before any of its text enters a prompt.
    """

    id: UUID
    payload: Mapping[str, object]
    collection_name: str


class LibraryDenseIndexReader(Protocol):
    """The read port the library publishes over its dense collections.

    The writer owns the index: ``LibraryQdrantStore`` also provisions, upserts
    and deletes, but a reader (the ``retrieval`` slice's search pipeline and
    neighbor expansion) is typed against this port and sees only these
    non-mutating operations.  ``verify_ready`` is the API's startup check and
    never creates a collection.
    """

    def close(self) -> None: ...

    def verify_ready(self) -> None: ...

    def search_authorized_version(
        self,
        *,
        collection_name: str,
        version_id: UUID,
        course_ref: str,
        query_vector: tuple[float, ...],
        limit: int,
        owner_user_id: str | None = None,
        timeout_seconds: int | None = None,
        search_profile: str = SEARCH_PROFILE_LIVE,
    ) -> list[LibrarySearchHit]: ...

    def search_authorized_adjacent_chunks(
        self,
        *,
        collection_name: str,
        version_id: UUID,
        resource_id: UUID,
        course_ref: str,
        extraction_manifest_digest: str,
        neighbor_indexes: tuple[int, ...],
        query_vector: tuple[float, ...],
        owner_user_id: str | None = None,
        timeout_seconds: int | None = None,
        search_profile: str = SEARCH_PROFILE_NEIGHBOR,
    ) -> list[LibrarySearchHit]: ...


class LibraryQdrantStore:
    """Minimal Qdrant I/O with explicit provision and post-write verification."""

    def __init__(self, *, url: str | None = None, api_key: str | None = None, client: QdrantClient | None = None) -> None:
        # Retained for import compatibility only; never resolve ambient credentials.
        del url, api_key  # Retired credentials are never resolved or used.
        self._client = client

    def close(self) -> None:
        """Release the client transport when this store belongs to a lifespan."""

        close_library_qdrant_client(self._client)

    def provision(self) -> None:
        raise LibraryQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def verify_ready(self) -> None:
        raise LibraryQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def upsert_verified(
        self,
        *,
        collection_name: str,
        points: Iterable[LibraryVectorPoint],
        heartbeat: Callable[[], None] | None = None,
    ) -> None:
        del collection_name, points, heartbeat  # Legacy inputs never reach an I/O boundary.
        raise LibraryQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def delete_version(self, *, collection_name: str, version_id: UUID) -> None:
        del collection_name, version_id  # Legacy inputs never reach an I/O boundary.
        raise LibraryQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def search_authorized_version(
        self,
        *,
        collection_name: str,
        version_id: UUID,
        course_ref: str,
        query_vector: tuple[float, ...],
        limit: int,
        owner_user_id: str | None = None,
        timeout_seconds: int | None = None,
        search_profile: str = SEARCH_PROFILE_LIVE,
    ) -> list[LibrarySearchHit]:
        del collection_name, version_id, course_ref, query_vector, limit, owner_user_id, timeout_seconds, search_profile  # Legacy inputs never reach an I/O boundary.
        raise LibraryQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def search_authorized_adjacent_chunks(
        self,
        *,
        collection_name: str,
        version_id: UUID,
        resource_id: UUID,
        course_ref: str,
        extraction_manifest_digest: str,
        neighbor_indexes: tuple[int, ...],
        query_vector: tuple[float, ...],
        owner_user_id: str | None = None,
        timeout_seconds: int | None = None,
        search_profile: str = SEARCH_PROFILE_NEIGHBOR,
    ) -> list[LibrarySearchHit]:
        del collection_name, version_id, resource_id, course_ref, extraction_manifest_digest, neighbor_indexes, query_vector, owner_user_id, timeout_seconds, search_profile  # Legacy inputs never reach an I/O boundary.
        raise LibraryQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def _validate_collection(self, collection_name: str) -> None:
        del collection_name  # Legacy inputs never reach an I/O boundary.
        raise LibraryQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    def _validate_indexes(self, collection_name: str, indexes: Mapping[str, PayloadSchemaType]) -> None:
        del collection_name, indexes  # Legacy inputs never reach an I/O boundary.
        raise LibraryQdrantError("legacy_index_retired: complete_tuple_filter_and_mediated_writer_required")

    @staticmethod
    def _validate_vector(vector: tuple[float, ...]) -> None:
        if len(vector) != VECTOR_SIZE or any(
            isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value))
            for value in vector
        ):
            raise LibraryQdrantError("library vectors must be finite 1024-dimensional numbers")

    @staticmethod
    def _payload_uuid(payload: Mapping[str, object], field_name: str) -> str:
        value = payload.get(field_name)
        try:
            return str(UUID(str(value)))
        except (TypeError, ValueError, AttributeError) as error:
            raise LibraryQdrantError(f"library payload {field_name} is invalid") from error

    @staticmethod
    def _payload_digest(payload: Mapping[str, object], field_name: str) -> str:
        value = payload.get(field_name)
        if not isinstance(value, str) or len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
            raise LibraryQdrantError(f"library payload {field_name} is invalid")
        return value

    @staticmethod
    def _require_collection(collection_name: str) -> None:
        require_known_collection(
            collection_name,
            known=_COLLECTION_INDEXES,
            message="unknown library collection",
            error_type=LibraryQdrantError,
        )
