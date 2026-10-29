"""Exact storage contracts for the versioned library Qdrant adapter."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from qdrant_client.models import Distance, PayloadSchemaType

from scr.stores.library.qdrant import (
    LibraryQdrantError,
    LibraryQdrantStore,
    LibraryVectorPoint,
    STUDENT_COLLECTION,
    UNIVERSITY_COLLECTION,
    VECTOR_SIZE,
    MAX_QDRANT_UPSERT_POINTS,
)


class _Qdrant:
    def __init__(self) -> None:
        self.collections: dict[str, dict] = {}
        self.created_indexes: list[tuple[str, str, PayloadSchemaType]] = []
        self.points: dict[str, dict[str, dict]] = {}
        self.corrupt_next_retrieve = False
        self.query_calls: list[dict[str, object]] = []

    def get_collections(self):
        return SimpleNamespace(collections=[SimpleNamespace(name=name) for name in self.collections])

    def create_collection(self, *, collection_name, vectors_config, optimizers_config=None):
        self.collections[collection_name] = {
            "vectors": vectors_config, "schema": {}, "optimizers": optimizers_config,
        }
        self.points.setdefault(collection_name, {})

    def get_collection(self, collection_name):
        item = self.collections[collection_name]
        return SimpleNamespace(
            config=SimpleNamespace(params=SimpleNamespace(vectors=item["vectors"])),
            payload_schema=item["schema"],
        )

    def create_payload_index(self, *, collection_name, field_name, field_schema, wait):
        assert wait is True
        self.collections[collection_name]["schema"][field_name] = field_schema
        self.created_indexes.append((collection_name, field_name, field_schema))

    def upsert(self, *, collection_name, points, wait):
        assert wait is True
        self.points[collection_name].update({str(point.id): dict(point.payload) for point in points})

    def retrieve(self, *, collection_name, ids, with_payload, with_vectors):
        assert with_payload is True and with_vectors is False
        returned = [SimpleNamespace(id=point_id, payload=dict(self.points[collection_name][point_id])) for point_id in ids if point_id in self.points[collection_name]]
        if self.corrupt_next_retrieve and returned:
            returned[0].payload["owner_user_id"] = "another-student"
            self.corrupt_next_retrieve = False
        return returned

    def delete(self, *, collection_name, points_selector, wait):
        assert wait is True
        version_id = points_selector.filter.must[0].match.value
        self.points[collection_name] = {
            point_id: payload for point_id, payload in self.points[collection_name].items()
            if payload.get("version_id") != version_id
        }

    def query_points(self, *, collection_name, query, query_filter, limit, with_payload, with_vectors, timeout=None, search_params=None):
        assert len(query) == VECTOR_SIZE and with_payload and not with_vectors
        assert timeout is None or 1 <= timeout <= 120
        self.query_calls.append({
            "limit": limit, "timeout": timeout, "filter": query_filter, "search_params": search_params,
        })
        expected = {
            condition.key: condition.match.value
            for condition in query_filter.must
            if hasattr(condition.match, "value")
        }
        any_values = {
            condition.key: set(condition.match.any)
            for condition in query_filter.must
            if hasattr(condition.match, "any")
        }
        points = [
            SimpleNamespace(id=point_id, score=0.8, payload=payload)
            for point_id, payload in self.points[collection_name].items()
            if (
                all(payload.get(key) == value for key, value in expected.items())
                and all(payload.get(key) in values for key, values in any_values.items())
            )
        ]
        return SimpleNamespace(points=points[:limit])


def _point(*, collection: str = STUDENT_COLLECTION) -> LibraryVectorPoint:
    return LibraryVectorPoint(
        id=uuid4(),
        vector=tuple(0.25 for _ in range(VECTOR_SIZE)),
        payload={
            "payload_version": 1,
            "source": "upload",
            "scope": "private" if collection == STUDENT_COLLECTION else "public",
            "resource_id": str(uuid4()),
            "version_id": str(uuid4()),
            "text_digest": "a" * 64,
            "owner_user_id": "student-a",
            "course_ref": "program:medicine|level:2|semester:1|course:anatomy",
            "chapter_ref": "chapter:1",
            "chunk_index": 0,
        },
    )


def test_provision_creates_only_new_versioned_collections_and_required_indexes() -> None:
    client = _Qdrant()
    store = LibraryQdrantStore(client=client)

    store.provision()

    assert set(client.collections) == {UNIVERSITY_COLLECTION, STUDENT_COLLECTION}
    assert client.collections[UNIVERSITY_COLLECTION]["vectors"].size == VECTOR_SIZE
    assert client.collections[UNIVERSITY_COLLECTION]["vectors"].distance == Distance.COSINE
    # ``lesson_ref`` and ``component`` (payload version 2, M13): LMS content
    # is public, so only the university collection indexes them.
    assert {field for collection, field, _ in client.created_indexes if collection == UNIVERSITY_COLLECTION} == {
        "version_id", "course_ref", "chapter_ref",
        "resource_id", "extraction_manifest_digest", "chunk_index",
        "lesson_ref", "component",
    }
    assert {field for collection, field, _ in client.created_indexes if collection == STUDENT_COLLECTION} == {
        "version_id", "owner_user_id", "course_ref", "chapter_ref",
        "resource_id", "extraction_manifest_digest", "chunk_index",
    }
    store.verify_ready()


def test_verify_ready_is_non_mutating_and_rejects_absent_collections() -> None:
    client = _Qdrant()
    store = LibraryQdrantStore(client=client)

    with pytest.raises(LibraryQdrantError, match="not provisioned"):
        store.verify_ready()
    assert client.collections == {}


def test_upsert_verified_requires_finite_1024_vectors_and_readback_identity() -> None:
    client = _Qdrant()
    store = LibraryQdrantStore(client=client)
    store.provision()
    point = _point()

    store.upsert_verified(collection_name=STUDENT_COLLECTION, points=[point])

    assert str(point.id) in client.points[STUDENT_COLLECTION]
    invalid = LibraryVectorPoint(id=uuid4(), vector=(1.0,), payload=point.payload)
    with pytest.raises(LibraryQdrantError, match="1024"):
        store.upsert_verified(collection_name=STUDENT_COLLECTION, points=[invalid])


def test_upsert_verified_rejects_unknown_collection_and_delete_is_version_scoped() -> None:
    client = _Qdrant()
    store = LibraryQdrantStore(client=client)
    store.provision()
    point = _point()
    store.upsert_verified(collection_name=STUDENT_COLLECTION, points=[point])

    with pytest.raises(LibraryQdrantError, match="unknown"):
        store.upsert_verified(collection_name="rag_private_uploads", points=[point])
    store.delete_version(collection_name=STUDENT_COLLECTION, version_id=UUID(point.payload["version_id"]))
    assert client.points[STUDENT_COLLECTION] == {}


def test_upsert_verified_reads_back_full_provenance_in_bounded_batches() -> None:
    client = _Qdrant()
    store = LibraryQdrantStore(client=client)
    store.provision()
    points = [_point() for _ in range(MAX_QDRANT_UPSERT_POINTS + 1)]

    heartbeats: list[str] = []
    store.upsert_verified(
        collection_name=STUDENT_COLLECTION,
        points=points,
        heartbeat=lambda: heartbeats.append("renew"),
    )

    assert len(client.points[STUDENT_COLLECTION]) == len(points)
    assert heartbeats == ["renew", "renew"]
    client.corrupt_next_retrieve = True
    with pytest.raises(LibraryQdrantError, match="provenance"):
        store.upsert_verified(collection_name=STUDENT_COLLECTION, points=[points[0]])


def test_provision_rejects_existing_wrong_payload_index_type() -> None:
    client = _Qdrant()
    client.create_collection(
        collection_name=UNIVERSITY_COLLECTION,
        vectors_config=SimpleNamespace(size=VECTOR_SIZE, distance=Distance.COSINE),
    )
    client.collections[UNIVERSITY_COLLECTION]["schema"]["version_id"] = PayloadSchemaType.INTEGER
    store = LibraryQdrantStore(client=client)

    with pytest.raises(LibraryQdrantError, match="incompatible"):
        store.provision()


def test_search_requires_authorized_version_course_and_private_owner_filter() -> None:
    client = _Qdrant()
    store = LibraryQdrantStore(client=client)
    store.provision()
    point = _point()
    store.upsert_verified(collection_name=STUDENT_COLLECTION, points=[point])

    hits = store.search_authorized_version(
        collection_name=STUDENT_COLLECTION,
        version_id=UUID(point.payload["version_id"]),
        course_ref=point.payload["course_ref"],
        owner_user_id="student-a",
        query_vector=tuple(0.1 for _ in range(VECTOR_SIZE)),
        limit=5,
    )

    assert [hit.id for hit in hits] == [point.id]
    assert [hit.collection_name for hit in hits] == [STUDENT_COLLECTION]
    with pytest.raises(LibraryQdrantError, match="owner"):
        store.search_authorized_version(
            collection_name=STUDENT_COLLECTION,
            version_id=UUID(point.payload["version_id"]),
            course_ref=point.payload["course_ref"],
            query_vector=tuple(0.1 for _ in range(VECTOR_SIZE)),
            limit=5,
        )


def test_adjacent_search_keeps_exact_selected_manifest_owner_and_real_query_score() -> None:
    client = _Qdrant()
    store = LibraryQdrantStore(client=client)
    store.provision()
    base = _point()
    seed = LibraryVectorPoint(
        id=base.id,
        vector=base.vector,
        payload={**base.payload, "extraction_manifest_digest": "b" * 64, "chunk_index": 1},
    )
    previous = LibraryVectorPoint(
        id=uuid4(), vector=seed.vector,
        payload={**seed.payload, "chunk_index": 0, "text_digest": "c" * 64},
    )
    next_chunk = LibraryVectorPoint(
        id=uuid4(), vector=seed.vector,
        payload={**seed.payload, "chunk_index": 2, "text_digest": "d" * 64},
    )
    foreign = LibraryVectorPoint(
        id=uuid4(), vector=seed.vector,
        payload={**seed.payload, "chunk_index": 0, "owner_user_id": "student-b", "text_digest": "e" * 64},
    )
    store.upsert_verified(collection_name=STUDENT_COLLECTION, points=[previous, next_chunk, foreign])

    hits = store.search_authorized_adjacent_chunks(
        collection_name=STUDENT_COLLECTION,
        version_id=UUID(seed.payload["version_id"]),
        resource_id=UUID(seed.payload["resource_id"]),
        course_ref=seed.payload["course_ref"],
        extraction_manifest_digest="b" * 64,
        neighbor_indexes=(0, 2),
        query_vector=tuple(0.1 for _ in range(VECTOR_SIZE)),
        owner_user_id="student-a",
        timeout_seconds=5,
    )

    assert [hit.id for hit in hits] == [previous.id, next_chunk.id]
    assert all(hit.score == 0.8 for hit in hits)
    assert all(hit.collection_name == STUDENT_COLLECTION for hit in hits)
    assert len(client.query_calls) == 1
    assert client.query_calls[0]["limit"] == 2
    assert client.query_calls[0]["timeout"] == 5


def test_shared_client_builder_binds_the_helper_qdrant_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both library stores build clients here, so the deadline lives here too."""

    import httpx

    import scr.helper as helper
    import scr.stores.library.qdrant as module

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("HTTP must not run")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)

    captured: dict[str, object] = {}

    class _Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(module, "QdrantClient", _Client)
    monkeypatch.setenv("RAVEN_LIBRARY_QDRANT_URL", "http://qdrant.invalid:6333")
    module.build_library_qdrant_client()
    assert captured["timeout"] == helper.QDRANT_TIMEOUT_SECONDS
    assert isinstance(captured["timeout"], int) and captured["timeout"] > 0


# ---------------------------------------------------------------------------
# P13: explicit HNSW / optimizer / quantization contracts and the per-path
# search-time sweep.  Before P13 the collections ran on implicit Qdrant
# defaults and no call site set ``SearchParams`` at all.
# ---------------------------------------------------------------------------

import scr.stores.library.qdrant as qdrant_module
from scr.stores.library.qdrant import (
    SEARCH_PROFILE_LIVE,
    SEARCH_PROFILE_NEIGHBOR,
    SEARCH_PROFILE_RECALL,
    _COLLECTION_INDEXES,
    library_hnsw_ef,
    library_search_params,
)


def test_provision_pins_the_hnsw_graph_shape_on_both_dense_collections() -> None:
    """``m=16``/``ef_construct=100`` are the server defaults, pinned explicitly.

    This is not a behaviour change; it stops a Qdrant upgrade from moving the
    graph shape under an already-indexed library without anyone noticing.
    """

    client = _Qdrant()
    LibraryQdrantStore(client=client).provision()

    assert set(client.collections) == {UNIVERSITY_COLLECTION, STUDENT_COLLECTION}
    for collection in (UNIVERSITY_COLLECTION, STUDENT_COLLECTION):
        vectors = client.collections[collection]["vectors"]
        assert vectors.hnsw_config is not None, "HNSW must not be left implicit"
        assert vectors.hnsw_config.m == 16
        assert vectors.hnsw_config.ef_construct == 100
        assert vectors.hnsw_config.full_scan_threshold == 10_000
        optimizers = client.collections[collection]["optimizers"]
        assert optimizers is not None, "the optimizer shape must not be left implicit"
        assert optimizers.default_segment_number == 2
        assert optimizers.indexing_threshold == 20_000


def test_hnsw_and_optimizer_values_have_exactly_one_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-pointing the single source moves every collection together."""

    monkeypatch.setattr(qdrant_module, "LIBRARY_HNSW_M", 24)
    monkeypatch.setattr(qdrant_module, "LIBRARY_HNSW_EF_CONSTRUCT", 160)
    monkeypatch.setattr(qdrant_module, "LIBRARY_QDRANT_SEGMENTS", 5)
    client = _Qdrant()
    LibraryQdrantStore(client=client).provision()

    for collection in (UNIVERSITY_COLLECTION, STUDENT_COLLECTION):
        assert client.collections[collection]["vectors"].hnsw_config.m == 24
        assert client.collections[collection]["vectors"].hnsw_config.ef_construct == 160
        assert client.collections[collection]["optimizers"].default_segment_number == 5


def test_scalar_quantization_is_off_by_default_and_opt_in_through_one_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quantization is lossy, so it is an operator decision, not a default."""

    monkeypatch.delenv("RAVEN_LIBRARY_QDRANT_SCALAR_QUANTIZATION", raising=False)
    client = _Qdrant()
    LibraryQdrantStore(client=client).provision()
    assert client.collections[STUDENT_COLLECTION]["vectors"].quantization_config is None
    # Without quantization there is nothing to rescore against.
    assert library_search_params(SEARCH_PROFILE_LIVE).quantization is None

    monkeypatch.setenv("RAVEN_LIBRARY_QDRANT_SCALAR_QUANTIZATION", "true")
    enabled = _Qdrant()
    LibraryQdrantStore(client=enabled).provision()
    for collection in (UNIVERSITY_COLLECTION, STUDENT_COLLECTION):
        quantization = enabled.collections[collection]["vectors"].quantization_config
        assert quantization is not None
        assert quantization.scalar.type == qdrant_module.ScalarType.INT8
        assert quantization.scalar.always_ram is True
    # Quantized storage without rescoring would return a quantized ordering.
    rescoring = library_search_params(SEARCH_PROFILE_LIVE).quantization
    assert rescoring is not None and rescoring.rescore is True and rescoring.ignore is False

    monkeypatch.setenv("RAVEN_LIBRARY_QDRANT_SCALAR_QUANTIZATION", "yes")
    with pytest.raises(RuntimeError, match="must be true or false"):
        qdrant_module.library_quantization_config()


def test_live_search_sets_an_explicit_hnsw_ef_per_path() -> None:
    """Every dense call site carries its own calibrated sweep width."""

    client = _Qdrant()
    store = LibraryQdrantStore(client=client)
    store.provision()
    point = _point()
    store.upsert_verified(collection_name=STUDENT_COLLECTION, points=[point])

    store.search_authorized_version(
        collection_name=STUDENT_COLLECTION,
        version_id=UUID(point.payload["version_id"]),
        course_ref=point.payload["course_ref"],
        owner_user_id="student-a",
        query_vector=tuple(0.1 for _ in range(VECTOR_SIZE)),
        limit=5,
    )
    ranked = client.query_calls[-1]["search_params"]
    assert ranked is not None, "search-time hnsw_ef must not be left to the server default"
    assert ranked.hnsw_ef == library_hnsw_ef(SEARCH_PROFILE_LIVE) == 128
    assert ranked.exact is False

    store.search_authorized_adjacent_chunks(
        collection_name=STUDENT_COLLECTION,
        version_id=UUID(point.payload["version_id"]),
        resource_id=UUID(point.payload["resource_id"]),
        course_ref=point.payload["course_ref"],
        extraction_manifest_digest="a" * 64,
        neighbor_indexes=(1,),
        query_vector=tuple(0.1 for _ in range(VECTOR_SIZE)),
        owner_user_id="student-a",
    )
    neighbor = client.query_calls[-1]["search_params"]
    # The neighbor filter fully determines the result set (one version, one
    # resource, one manifest, at most two literal chunk indexes), so this path
    # is searched exactly: approximating it could only drop points the caller
    # already authorized, in exchange for not scoring two vectors.
    assert neighbor is not None and neighbor.exact is True
    assert neighbor.hnsw_ef == library_hnsw_ef(SEARCH_PROFILE_NEIGHBOR)

    # The recall profile stays available for offline evaluation, which must
    # not under-report recall because of a latency-tuned sweep.
    store.search_authorized_version(
        collection_name=STUDENT_COLLECTION,
        version_id=UUID(point.payload["version_id"]),
        course_ref=point.payload["course_ref"],
        owner_user_id="student-a",
        query_vector=tuple(0.1 for _ in range(VECTOR_SIZE)),
        limit=5,
        search_profile=SEARCH_PROFILE_RECALL,
    )
    assert client.query_calls[-1]["search_params"].hnsw_ef == library_hnsw_ef(SEARCH_PROFILE_RECALL) == 256
    # The evaluation sweep must be at least as wide as the live one, never
    # narrower, or evaluation would under-report what students actually get.
    assert library_hnsw_ef(SEARCH_PROFILE_RECALL) > library_hnsw_ef(SEARCH_PROFILE_LIVE)


def test_unknown_search_profile_is_refused_before_any_qdrant_io() -> None:
    class _Forbidden:
        def __getattr__(self, name):  # pragma: no cover - must never be reached
            raise AssertionError(f"an unknown profile must not reach Qdrant ({name})")

    store = LibraryQdrantStore(client=_Forbidden())
    with pytest.raises(LibraryQdrantError, match="search profile is unknown"):
        store.search_authorized_version(
            collection_name=STUDENT_COLLECTION,
            version_id=uuid4(),
            course_ref="course/x",
            owner_user_id="student-a",
            query_vector=tuple(0.1 for _ in range(VECTOR_SIZE)),
            limit=5,
            search_profile="fastest-possible",
        )


def test_every_payload_field_used_to_fence_a_query_is_indexed() -> None:
    """The P13 audit, enforced rather than written down.

    An unindexed filter field makes Qdrant fall back to a payload scan whose
    cost grows with the collection.  For ``owner_user_id`` that would mean the
    private-material fence getting slower as the library grows.
    """

    client = _Qdrant()
    store = LibraryQdrantStore(client=client)
    store.provision()
    point = _point()
    store.upsert_verified(collection_name=STUDENT_COLLECTION, points=[point])
    version_id = UUID(point.payload["version_id"])

    store.search_authorized_version(
        collection_name=STUDENT_COLLECTION, version_id=version_id,
        course_ref=point.payload["course_ref"], owner_user_id="student-a",
        query_vector=tuple(0.1 for _ in range(VECTOR_SIZE)), limit=5,
    )
    store.search_authorized_adjacent_chunks(
        collection_name=STUDENT_COLLECTION, version_id=version_id,
        resource_id=UUID(point.payload["resource_id"]),
        course_ref=point.payload["course_ref"],
        extraction_manifest_digest="a" * 64, neighbor_indexes=(1,),
        query_vector=tuple(0.1 for _ in range(VECTOR_SIZE)), owner_user_id="student-a",
    )

    filtered = {
        condition.key
        for call in client.query_calls
        for condition in call["filter"].must
    }
    # ``delete_version`` fences on this one too.
    filtered.add("version_id")
    assert filtered == {
        "version_id", "course_ref", "owner_user_id",
        "resource_id", "extraction_manifest_digest", "chunk_index",
    }
    missing = filtered - set(_COLLECTION_INDEXES[STUDENT_COLLECTION])
    assert missing == set(), f"filtered but unindexed payload fields: {sorted(missing)}"
    # The public collection is fenced on the same fields minus the owner.
    assert (filtered - {"owner_user_id"}) <= set(_COLLECTION_INDEXES[UNIVERSITY_COLLECTION])


def test_api_readiness_path_performs_zero_provisioning_calls() -> None:
    """The API checks readiness; only the library worker provisions.

    P13 added ``create_collection`` arguments and new payload indexes.  None of
    that may leak provisioning behaviour into the API process.
    """

    from scr.stores.library.search_pipeline import LibraryPipelineReadiness

    class _Provisioned:
        def __init__(self) -> None:
            self.mutations: list[str] = []

        def get_collections(self):
            return SimpleNamespace(
                collections=[SimpleNamespace(name=name) for name in _COLLECTION_INDEXES]
            )

        def get_collection(self, collection_name):
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(
                        vectors=SimpleNamespace(size=VECTOR_SIZE, distance=Distance.COSINE)
                    )
                ),
                payload_schema=dict(_COLLECTION_INDEXES[collection_name]),
            )

        def create_collection(self, **_kwargs):
            self.mutations.append("create_collection")

        def create_payload_index(self, **_kwargs):
            self.mutations.append("create_payload_index")

        def upsert(self, **_kwargs):
            self.mutations.append("upsert")

        def close(self) -> None:
            pass

    client = _Provisioned()

    class _Embedder:
        def validate_configuration(self) -> None:
            pass

        def close(self) -> None:
            pass

    readiness = LibraryPipelineReadiness(
        qdrant=LibraryQdrantStore(client=client), embedder=_Embedder()
    )
    readiness.check_ready()
    readiness.close()
    assert client.mutations == []
