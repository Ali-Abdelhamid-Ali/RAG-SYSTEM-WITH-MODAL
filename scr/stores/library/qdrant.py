"""Versioned, access-filtered Qdrant storage for the durable library worker.

The worker supplies only records already authorized by the SQL library core.  This
module does not decide access, activate versions, or delete originals.

Applying P13 tuning to collections that already exist
-----------------------------------------------------
``provision`` only configures a collection it *creates*; it never recreates or
reconfigures an existing one, by design.  So a library that was indexed before
P13 keeps whatever Qdrant defaults it was born with until an operator applies
the new settings deliberately.  The procedure, per physical collection:

1. ``PATCH /collections/<name>`` with ``hnsw_config`` and
   ``optimizers_config`` (and ``quantization_config`` only if the operator has
   decided to enable it) matching the values below.  For the two *hybrid*
   collections the dense settings must be sent under
   ``vectors.dense.hnsw_config``: Qdrant silently ignores a collection-level
   ``hnsw_config`` for a collection with named vectors, so sending it at the
   top level would report success and change nothing.
2. Qdrant then rebuilds the HNSW graph in the background.  **This does not
   re-embed anything.**  The vectors are already stored in the collection, so
   the rebuild reads them from Qdrant's own segments — no embedding provider,
   no GPU, no model call, and therefore **zero paid cost**.
3. The time cost is not zero.  Expect minutes per collection at MVP scale, and
   during the rebuild the collection reports a non-green status, answers from a
   mix of old and new segments, and serves searches more slowly.  Run it in a
   maintenance window, or accept degraded retrieval latency while it runs.
4. Changing ``quantization_config`` additionally rewrites the quantized copies;
   that too reads only stored vectors and costs nothing paid.
5. Payload indexes added after the fact are created by ``provision`` on the
   next worker startup, because ``provision`` adds missing indexes to existing
   collections even though it does not touch vector configuration.

Nothing in this file performs that migration: provisioning belongs to the
library worker, and the API-side readiness check stays strictly
non-provisioning.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from typing import Any, Callable, Iterable, Mapping, Protocol
from uuid import UUID

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    HnswConfigDiff,
    MatchAny,
    MatchValue,
    OptimizersConfigDiff,
    PayloadSchemaType,
    PointStruct,
    QuantizationSearchParams,
    ScalarQuantization,
    ScalarQuantizationConfig,
    ScalarType,
    SearchParams,
    SparseIndexParams,
    SparseVectorParams,
    VectorParams,
)

from scr.helper import QDRANT_TIMEOUT_SECONDS, _integer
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
    """Build the single client shape every library Qdrant store uses.

    Both the dense and the hybrid store resolve their URL and API key here and
    inherit the one ``QDRANT_TIMEOUT_SECONDS`` deadline.  A second, independent
    default would let a wedged Qdrant hang a retrieval call on a request path a
    student is waiting on.
    """

    configured_url = (url or os.getenv("RAVEN_LIBRARY_QDRANT_URL", "")).strip()
    if not configured_url:
        raise error_type("RAVEN_LIBRARY_QDRANT_URL is required")
    return QdrantClient(
        url=configured_url,
        api_key=api_key if api_key is not None else (os.getenv("RAVEN_LIBRARY_QDRANT_API_KEY") or None),
        timeout=QDRANT_TIMEOUT_SECONDS,
    )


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
        if client is None:
            client = build_library_qdrant_client(
                url=url, api_key=api_key, error_type=LibraryQdrantError
            )
        self._client = client

    def close(self) -> None:
        """Release the client transport when this store belongs to a lifespan."""

        close_library_qdrant_client(self._client)

    def provision(self) -> None:
        """Create absent new collections or validate existing ones; never recreate."""

        existing = {item.name for item in self._client.get_collections().collections}
        for collection_name, indexes in _COLLECTION_INDEXES.items():
            if collection_name not in existing:
                self._client.create_collection(
                    collection_name=collection_name,
                    vectors_config=library_dense_vector_params(),
                    optimizers_config=library_optimizers_config(),
                )
            self._validate_collection(collection_name)
            info = self._client.get_collection(collection_name)
            schema = getattr(info, "payload_schema", None)
            if schema is None:
                raise LibraryQdrantError("Qdrant did not return payload-index metadata")
            for field_name, field_type in indexes.items():
                if field_name not in schema:
                    self._client.create_payload_index(
                        collection_name=collection_name,
                        field_name=field_name,
                        field_schema=field_type,
                        wait=True,
                    )
            self._validate_indexes(collection_name, indexes)

    def verify_ready(self) -> None:
        """Validate isolated collections without creating or modifying them."""

        existing = {item.name for item in self._client.get_collections().collections}
        if set(_COLLECTION_INDEXES) - existing:
            raise LibraryQdrantError("library Qdrant collections are not provisioned")
        for collection_name, indexes in _COLLECTION_INDEXES.items():
            self._validate_collection(collection_name)
            self._validate_indexes(collection_name, indexes)

    def upsert_verified(
        self,
        *,
        collection_name: str,
        points: Iterable[LibraryVectorPoint],
        heartbeat: Callable[[], None] | None = None,
    ) -> None:
        """Upsert chunks and read them back before the SQL worker marks a version indexed."""

        self._require_collection(collection_name)
        materialized = list(points)
        if not materialized:
            raise LibraryQdrantError("library index requires at least one chunk")
        identifiers: list[str] = []
        structs: list[PointStruct] = []
        expected: dict[str, str] = {}
        for point in materialized:
            point_id = str(point.id)
            if point_id in expected:
                raise LibraryQdrantError("library point IDs must be unique")
            self._validate_vector(point.vector)
            payload = dict(point.payload)
            version_id = self._payload_uuid(payload, "version_id")
            text_digest = self._payload_digest(payload, "text_digest")
            validate_lms_payload_fields(payload, private=collection_name == STUDENT_COLLECTION)
            # Force a JSON-safe, canonical payload before it crosses the
            # vector boundary.  Readback compares all provenance fields,
            # including the text and scope—not merely identity hashes.
            try:
                expected[point_id] = json.dumps(
                    payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
            except (TypeError, ValueError) as error:
                raise LibraryQdrantError("library payload is not JSON-safe") from error
            identifiers.append(point_id)
            structs.append(PointStruct(id=point_id, vector=list(point.vector), payload=payload))
        for offset in range(0, len(structs), MAX_QDRANT_UPSERT_POINTS):
            if heartbeat is not None:
                heartbeat()
            batch = structs[offset : offset + MAX_QDRANT_UPSERT_POINTS]
            batch_ids = identifiers[offset : offset + MAX_QDRANT_UPSERT_POINTS]
            self._client.upsert(collection_name=collection_name, points=batch, wait=True)
            received = self._client.retrieve(
                collection_name=collection_name,
                ids=batch_ids,
                with_payload=True,
                with_vectors=False,
            )
            actual = {str(point.id): dict(point.payload or {}) for point in received}
            if set(actual) != set(batch_ids):
                raise LibraryQdrantError("Qdrant readback did not contain every indexed chunk")
            for point_id in batch_ids:
                try:
                    actual_payload = json.dumps(
                        actual[point_id], ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    )
                except (TypeError, ValueError) as error:
                    raise LibraryQdrantError("Qdrant readback payload is not JSON-safe") from error
                if actual_payload != expected[point_id]:
                    raise LibraryQdrantError("Qdrant readback did not preserve chunk provenance")

    def delete_version(self, *, collection_name: str, version_id: UUID) -> None:
        """Delete only one superseded/deletion-approved version after SQL lease checks."""

        self._require_collection(collection_name)
        self._client.delete(
            collection_name=collection_name,
            points_selector=FilterSelector(
                filter=Filter(must=[FieldCondition(key="version_id", match=MatchValue(value=str(version_id)))])
            ),
            wait=True,
        )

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
        """Search one DB-authorized active version while its SQL lease is held.

        The caller must have already checked actor grants, active-version state,
        and acquired a `rag_library_search_leases` record.  This method repeats
        only the vector-store boundary filters; it never treats a Qdrant hit as
        access evidence.
        """

        self._require_collection(collection_name)
        self._validate_vector(query_vector)
        # Resolve the sweep width before any I/O: an unknown profile must fail
        # as a refusal, not as a half-issued Qdrant query.
        search_params = library_search_params(search_profile)
        if not 1 <= limit <= 100:
            raise LibraryQdrantError("library search limit is invalid")
        if timeout_seconds is not None and not 1 <= timeout_seconds <= 120:
            raise LibraryQdrantError("library search timeout is invalid")
        if not isinstance(course_ref, str) or not course_ref:
            raise LibraryQdrantError("library course filter is invalid")
        conditions = [
            FieldCondition(key="version_id", match=MatchValue(value=str(version_id))),
            FieldCondition(key="course_ref", match=MatchValue(value=course_ref)),
        ]
        if collection_name == STUDENT_COLLECTION:
            if not isinstance(owner_user_id, str) or not owner_user_id:
                raise LibraryQdrantError("private library search requires an owner filter")
            conditions.append(FieldCondition(key="owner_user_id", match=MatchValue(value=owner_user_id)))
        elif owner_user_id is not None:
            raise LibraryQdrantError("public library search must not carry a private owner filter")
        result = self._client.query_points(
            collection_name=collection_name,
            query=list(query_vector),
            query_filter=Filter(must=conditions),
            limit=limit,
            with_payload=True,
            with_vectors=False,
            timeout=timeout_seconds,
            search_params=search_params,
        )
        points = getattr(result, "points", result)
        if not isinstance(points, list):
            raise LibraryQdrantError("Qdrant search response is invalid")
        hits: list[LibrarySearchHit] = []
        for point in points:
            try:
                point_id = UUID(str(point.id))
                score = float(point.score)
                payload = dict(point.payload or {})
            except (TypeError, ValueError, AttributeError) as error:
                raise LibraryQdrantError("Qdrant search response is invalid") from error
            if not math.isfinite(score):
                raise LibraryQdrantError("Qdrant search score is invalid")
            if payload.get("version_id") != str(version_id) or payload.get("course_ref") != course_ref:
                raise LibraryQdrantError("Qdrant search response crossed an authorization filter")
            if collection_name == STUDENT_COLLECTION and payload.get("owner_user_id") != owner_user_id:
                raise LibraryQdrantError("Qdrant search response crossed an authorization filter")
            hits.append(LibrarySearchHit(
                id=point_id, score=score, payload=payload, collection_name=collection_name
            ))
        return hits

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
        """Score only exact, selected-version neighbor chunk indexes.

        This is deliberately a small set of filtered vector queries instead
        of an unbounded same-course scan.  The caller has already acquired
        SQL leases for every candidate; this repeats the candidate's vector
        boundary filters and requires the immutable extraction manifest.
        """

        self._require_collection(collection_name)
        self._validate_vector(query_vector)
        search_params = library_search_params(search_profile)
        if not isinstance(course_ref, str) or not course_ref:
            raise LibraryQdrantError("library course filter is invalid")
        if (
            not isinstance(extraction_manifest_digest, str)
            or len(extraction_manifest_digest) != 64
            or any(character not in "0123456789abcdef" for character in extraction_manifest_digest)
        ):
            raise LibraryQdrantError("library extraction manifest filter is invalid")
        if (
            not isinstance(neighbor_indexes, tuple)
            or not neighbor_indexes
            or len(neighbor_indexes) > 2
            or any(not isinstance(index, int) or isinstance(index, bool) or index < 0 for index in neighbor_indexes)
            or len(set(neighbor_indexes)) != len(neighbor_indexes)
        ):
            raise LibraryQdrantError("library neighbor indexes are invalid")
        if timeout_seconds is not None and not 1 <= timeout_seconds <= 120:
            raise LibraryQdrantError("library search timeout is invalid")
        conditions = [
            FieldCondition(key="version_id", match=MatchValue(value=str(version_id))),
            FieldCondition(key="resource_id", match=MatchValue(value=str(resource_id))),
            FieldCondition(key="course_ref", match=MatchValue(value=course_ref)),
            FieldCondition(
                key="extraction_manifest_digest",
                match=MatchValue(value=extraction_manifest_digest),
            ),
        ]
        if collection_name == STUDENT_COLLECTION:
            if not isinstance(owner_user_id, str) or not owner_user_id:
                raise LibraryQdrantError("private library search requires an owner filter")
            conditions.append(FieldCondition(key="owner_user_id", match=MatchValue(value=owner_user_id)))
        elif owner_user_id is not None:
            raise LibraryQdrantError("public library search must not carry a private owner filter")

        # Ask Qdrant once for both physical neighbours.  Two independent
        # calls could each spend the full caller deadline and violate the
        # bounded neighbour-expansion window before the caller regains
        # control.
        result = self._client.query_points(
            collection_name=collection_name,
            query=list(query_vector),
            query_filter=Filter(
                must=[
                    *conditions,
                    FieldCondition(key="chunk_index", match=MatchAny(any=list(neighbor_indexes))),
                ]
            ),
            limit=len(neighbor_indexes),
            with_payload=True,
            with_vectors=False,
            timeout=timeout_seconds,
            search_params=search_params,
        )
        points = getattr(result, "points", result)
        if not isinstance(points, list) or len(points) > len(neighbor_indexes):
            raise LibraryQdrantError("Qdrant adjacent search response is invalid")

        by_index: dict[int, LibrarySearchHit] = {}
        requested_indexes = set(neighbor_indexes)
        for point in points:
            try:
                point_id = UUID(str(point.id))
                score = float(point.score)
                payload = dict(point.payload or {})
            except (TypeError, ValueError, AttributeError) as error:
                raise LibraryQdrantError("Qdrant adjacent search response is invalid") from error
            if not math.isfinite(score):
                raise LibraryQdrantError("Qdrant adjacent search score is invalid")
            if (
                payload.get("version_id") != str(version_id)
                or payload.get("resource_id") != str(resource_id)
                or payload.get("course_ref") != course_ref
                or payload.get("extraction_manifest_digest") != extraction_manifest_digest
                or payload.get("chunk_index") not in requested_indexes
                or (collection_name == STUDENT_COLLECTION and payload.get("owner_user_id") != owner_user_id)
            ):
                raise LibraryQdrantError("Qdrant adjacent search crossed an authorization filter")
            chunk_index = payload["chunk_index"]
            if chunk_index in by_index:
                raise LibraryQdrantError("Qdrant adjacent search returned duplicate chunk indexes")
            by_index[chunk_index] = LibrarySearchHit(
                id=point_id, score=score, payload=payload, collection_name=collection_name
            )
        return [by_index[index] for index in neighbor_indexes if index in by_index]

    def _validate_collection(self, collection_name: str) -> None:
        info = self._client.get_collection(collection_name)
        vectors = getattr(getattr(info, "config", None), "params", None)
        vectors = getattr(vectors, "vectors", None)
        if isinstance(vectors, dict) or getattr(vectors, "size", None) != VECTOR_SIZE or getattr(vectors, "distance", None) != Distance.COSINE:
            raise LibraryQdrantError("existing library collection has incompatible vector configuration")

    def _validate_indexes(self, collection_name: str, indexes: Mapping[str, PayloadSchemaType]) -> None:
        schema = getattr(self._client.get_collection(collection_name), "payload_schema", None)
        if schema is None:
            raise LibraryQdrantError("Qdrant did not return payload-index metadata")
        for field_name, expected_type in indexes.items():
            actual = schema.get(field_name)
            actual_type = getattr(actual, "data_type", actual)
            if actual_type != expected_type:
                raise LibraryQdrantError("Qdrant payload indexes are incomplete or incompatible")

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
