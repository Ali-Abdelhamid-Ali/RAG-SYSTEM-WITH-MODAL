"""Shared Qdrant settings and contracts for the library's hybrid collections.

The library indexes into one profile, ``hybrid-v1`` (``hybrid_qdrant.py``).
The dense-only ``dense-v1`` store and its ``university_materials`` /
``student_materials`` collections were removed on 2026-11-08 (release track
D1): production held no active dense-v1 version and both collections were
empty.  ``dense-v1`` survives only as a read-only value of historical SQL rows.

This module owns what every library Qdrant client shares: one typed settings
object (``LibraryQdrantSettings``, read once at the process edge and passed to
the store), the one bounded client shape, the collection tuning builders, the
search sweep profiles, and the LMS payload-field contract.

Applying tuning to collections that already exist
-------------------------------------------------
``provision`` only configures a collection it *creates*; it never recreates or
reconfigures an existing one, by design.  To apply new values to an existing
hybrid collection, ``PATCH /collections/<name>`` with the dense settings under
``vectors.dense.hnsw_config`` (Qdrant silently ignores a collection-level
``hnsw_config`` for named vectors) and ``optimizers_config``.  Qdrant then
rebuilds the HNSW graph from its own stored vectors: no re-embedding, no GPU
and no paid call, but minutes of degraded latency per collection.  Payload
indexes added later are created by ``provision`` on the next worker start.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from typing import Mapping
from uuid import UUID

import httpx
from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    HnswConfigDiff,
    OptimizersConfigDiff,
    QuantizationSearchParams,
    ScalarQuantization,
    ScalarQuantizationConfig,
    ScalarType,
    SearchParams,
    SparseIndexParams,
    SparseVectorParams,
    VectorParams,
)

from scr.shared.env_flags import strict_boolean

from .contracts import LMS_RESOURCE_COMPONENTS


__all__ = [
    "AdjacentRequest",
    "LibraryAdjacentChunk",
    "LibraryQdrantError",
    "LibraryQdrantSettings",
    "SEARCH_PROFILE_LIVE",
    "SEARCH_PROFILE_NEIGHBOR",
    "SEARCH_PROFILE_RECALL",
    "VECTOR_SIZE",
    "build_library_qdrant_client",
    "close_library_qdrant_client",
    "require_known_collection",
    "validate_lms_payload_fields",
]


VECTOR_SIZE = 1024

# Search-time ``hnsw_ef``, one calibrated value per retrieval path.
SEARCH_PROFILE_LIVE = "live"
SEARCH_PROFILE_RECALL = "recall"
SEARCH_PROFILE_NEIGHBOR = "neighbor"


class LibraryQdrantError(RuntimeError):
    """A safe storage failure; callers map it to a fenced retry or a hard failure."""


@dataclass(frozen=True, slots=True)
class _IntegerSetting:
    env: str
    default: int
    minimum: int


#: One row per integer setting: (field name) -> env name, default, minimum.
#: The names, defaults and minimums are exactly the pre-D3 import-time reads.
_INTEGER_SETTINGS: dict[str, _IntegerSetting] = {
    "timeout_seconds": _IntegerSetting("QDRANT_TIMEOUT_SECONDS", 10, 1),
    # ``m=16`` / ``ef_construct=100`` / ``full_scan_threshold=10000`` are the
    # Qdrant server defaults, pinned so an upgrade cannot move the graph shape.
    "hnsw_m": _IntegerSetting("RAVEN_LIBRARY_QDRANT_HNSW_M", 16, 4),
    "hnsw_ef_construct": _IntegerSetting("RAVEN_LIBRARY_QDRANT_HNSW_EF_CONSTRUCT", 100, 4),
    "full_scan_threshold_kb": _IntegerSetting("RAVEN_LIBRARY_QDRANT_FULL_SCAN_THRESHOLD_KB", 10_000, 1),
    # Measured on Qdrant v1.13.6, 20 000 x 1024-dim vectors: 2 segments built
    # the HNSW graph and used 49% less resident memory than the per-CPU default.
    "segments": _IntegerSetting("RAVEN_LIBRARY_QDRANT_SEGMENTS", 2, 1),
    "indexing_threshold_kb": _IntegerSetting("RAVEN_LIBRARY_QDRANT_INDEXING_THRESHOLD_KB", 20_000, 0),
    # Student-facing sweep: recall rose with ``hnsw_ef`` 32->256 while p50
    # latency stayed flat (1.6-2.5 ms), so the live value sits above the
    # implicit server default.  Offline evaluation uses the wider ``recall``.
    "live_hnsw_ef": _IntegerSetting("RAVEN_LIBRARY_QDRANT_SEARCH_HNSW_EF", 128, 4),
    "recall_hnsw_ef": _IntegerSetting("RAVEN_LIBRARY_QDRANT_RECALL_HNSW_EF", 256, 4),
}

_BOOLEAN_SETTINGS: dict[str, tuple[str, bool]] = {
    # int8 quantization measured worse at MVP scale (+54 MB, higher p50), so off.
    "scalar_quantization": ("RAVEN_LIBRARY_QDRANT_SCALAR_QUANTIZATION", False),
    # On-disk sparse index halved sparse query speed for no memory gain, so off.
    "sparse_on_disk": ("RAVEN_LIBRARY_QDRANT_SPARSE_ON_DISK", False),
}


def _read_integer(environ: Mapping[str, str], setting: _IntegerSetting) -> int:
    raw = environ.get(setting.env)
    if raw is None or not raw.strip():
        return setting.default
    try:
        parsed = int(raw)
    except ValueError as error:
        raise RuntimeError(f"{setting.env} must be an integer") from error
    if parsed < setting.minimum:
        raise RuntimeError(f"{setting.env} must be at least {setting.minimum}")
    return parsed


KEEPALIVE_EXPIRY_ENV = "RAVEN_LIBRARY_QDRANT_KEEPALIVE_EXPIRY_SECONDS"
KEEPALIVE_EXPIRY_DEFAULT = 2.0
KEEPALIVE_EXPIRY_MAX = 60.0


@dataclass(frozen=True, slots=True)
class LibraryQdrantSettings:
    """Every library Qdrant knob, typed and validated once (D3, CLAUDE.md §11).

    Built at the process edge with :meth:`from_environment` and passed to the
    store; nothing in this package reads these variables at import time.
    """

    url: str = ""
    api_key: str | None = field(default=None, repr=False)
    timeout_seconds: int = 10
    hnsw_m: int = 16
    hnsw_ef_construct: int = 100
    full_scan_threshold_kb: int = 10_000
    segments: int = 2
    indexing_threshold_kb: int = 20_000
    live_hnsw_ef: int = 128
    recall_hnsw_ef: int = 256
    scalar_quantization: bool = False
    sparse_on_disk: bool = False
    #: Seconds an idle connection is kept for reuse.  Qdrant (actix) closes an
    #: idle keep-alive connection after 5 s, httpx's default; equal windows race,
    #: and a request on the closing connection failed a question in the
    #: 2026-11-29 300-question burst.  Kept below the server's window.
    keepalive_expiry_seconds: float = KEEPALIVE_EXPIRY_DEFAULT

    def __post_init__(self) -> None:
        if not isinstance(self.url, str):
            raise ValueError("RAVEN_LIBRARY_QDRANT_URL is invalid")
        if self.api_key is not None and not isinstance(self.api_key, str):
            raise ValueError("RAVEN_LIBRARY_QDRANT_API_KEY is invalid")
        for name, setting in _INTEGER_SETTINGS.items():
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < setting.minimum:
                raise ValueError(f"{setting.env} must be an integer of at least {setting.minimum}")
        for name, (env, _default) in _BOOLEAN_SETTINGS.items():
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{env} must be true or false")
        expiry = self.keepalive_expiry_seconds
        if (isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not math.isfinite(expiry)
                or not 0 < expiry <= KEEPALIVE_EXPIRY_MAX):
            raise ValueError(f"{KEEPALIVE_EXPIRY_ENV} must be a number in (0, {KEEPALIVE_EXPIRY_MAX:g}]")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "LibraryQdrantSettings":
        env = os.environ if environ is None else environ
        return cls(
            url=(env.get("RAVEN_LIBRARY_QDRANT_URL") or "").strip(),
            api_key=env.get("RAVEN_LIBRARY_QDRANT_API_KEY") or None,
            **{name: _read_integer(env, setting) for name, setting in _INTEGER_SETTINGS.items()},
            **{
                name: strict_boolean(env_name, env.get(env_name), default=default)
                for name, (env_name, default) in _BOOLEAN_SETTINGS.items()
            },
            keepalive_expiry_seconds=_read_keepalive_expiry(env),
        )

    def hnsw_config(self) -> HnswConfigDiff:
        """The one dense-graph shape the hybrid collections are created with."""

        return HnswConfigDiff(
            m=self.hnsw_m, ef_construct=self.hnsw_ef_construct, full_scan_threshold=self.full_scan_threshold_kb,
        )

    def optimizers_config(self) -> OptimizersConfigDiff:
        return OptimizersConfigDiff(
            default_segment_number=self.segments, indexing_threshold=self.indexing_threshold_kb,
        )

    def quantization_config(self) -> ScalarQuantization | None:
        """int8 scalar quantization (``always_ram``), or ``None`` when off."""

        if not self.scalar_quantization:
            return None
        return ScalarQuantization(
            scalar=ScalarQuantizationConfig(type=ScalarType.INT8, quantile=0.99, always_ram=True)
        )

    def dense_vector_params(self) -> VectorParams:
        """Dense params, attached to the ``dense`` named vector (never collection level)."""

        return VectorParams(
            size=VECTOR_SIZE, distance=Distance.COSINE,
            hnsw_config=self.hnsw_config(), quantization_config=self.quantization_config(),
        )

    def sparse_vector_params(self) -> SparseVectorParams:
        """The sparse inverted index has no graph; residency is its only lever."""

        return SparseVectorParams(index=SparseIndexParams(on_disk=self.sparse_on_disk))

    def hnsw_ef(self, profile: str) -> int:
        """One retrieval path's sweep width; the neighbor path shares the live one."""

        if profile in (SEARCH_PROFILE_LIVE, SEARCH_PROFILE_NEIGHBOR):
            return self.live_hnsw_ef
        if profile == SEARCH_PROFILE_RECALL:
            return self.recall_hnsw_ef
        raise LibraryQdrantError("library search profile is unknown")

    def search_params(self, profile: str) -> SearchParams:
        """Explicit dense search parameters; the neighbor path is searched exactly."""

        quantization = (
            QuantizationSearchParams(ignore=False, rescore=True, oversampling=2.0)
            if self.scalar_quantization
            else None
        )
        return SearchParams(
            hnsw_ef=self.hnsw_ef(profile),
            exact=profile == SEARCH_PROFILE_NEIGHBOR,
            quantization=quantization,
        )


def _read_keepalive_expiry(env: Mapping[str, str]) -> float:
    raw = (env.get(KEEPALIVE_EXPIRY_ENV) or "").strip()
    if not raw:
        return KEEPALIVE_EXPIRY_DEFAULT
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{KEEPALIVE_EXPIRY_ENV} must be a number") from exc


def build_library_qdrant_client(
    *,
    settings: LibraryQdrantSettings,
    url: str | None = None,
    api_key: str | None = None,
    error_type: type[LibraryQdrantError] = LibraryQdrantError,
) -> QdrantClient:
    """Build the single bounded client shape every library Qdrant store uses.

    An explicit ``url``/``api_key`` overrides the settings (tools and tests);
    the deadline is always ``settings.timeout_seconds``, so a wedged Qdrant
    cannot hang a retrieval call a student is waiting on.
    """

    configured_url = (url or settings.url).strip()
    if not configured_url:
        raise error_type("RAVEN_LIBRARY_QDRANT_URL is required")
    return QdrantClient(
        url=configured_url,
        api_key=api_key if api_key is not None else settings.api_key,
        timeout=settings.timeout_seconds,
        # httpx's own pool sizes, with the idle window below the server's.
        limits=httpx.Limits(
            max_connections=100, max_keepalive_connections=20, keepalive_expiry=settings.keepalive_expiry_seconds,
        ),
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
    """Reject any collection name outside a store's own physical registry (no I/O)."""

    if collection_name not in known:
        raise error_type(message)


@dataclass(frozen=True, slots=True)
class AdjacentRequest:
    """The neighbours of one authorized seed (plan 2026-11-11, wave 2.2d)."""

    version_id: UUID
    resource_id: UUID
    course_ref: str
    extraction_manifest_digest: str
    neighbor_indexes: tuple[int, ...]
    owner_user_id: str | None = None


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
