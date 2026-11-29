"""Unit contracts for isolated hybrid named-vector storage."""
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from qdrant_client.models import Distance, PayloadSchemaType

from hashlib import sha256

from scr.stores.library.hybrid_qdrant import (
    HYBRID_DENSE_VECTOR,
    HYBRID_INDEX_PROFILE,
    HYBRID_SPARSE_VECTOR,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridLibraryVectorPoint,
    HybridQdrantError,
    HybridRawSearchHit,
    LibraryHybridQdrantStore,
    fuse_global_rrf,
)
from scr.stores.library.qdrant import VECTOR_SIZE


class _Qdrant:
    def __init__(self):
        self.collections, self.points, self.calls = {}, {}, []

    def get_collections(self):
        return SimpleNamespace(collections=[SimpleNamespace(name=n) for n in self.collections])

    def create_collection(self, *, collection_name, vectors_config, sparse_vectors_config, **extra):
        self.collections[collection_name] = {
            "vectors": vectors_config, "sparse": sparse_vectors_config, "schema": {},
            "optimizers": extra.get("optimizers_config"), "extra": extra,
        }
        self.points[collection_name] = {}

    def get_collection(self, collection_name):
        item = self.collections[collection_name]
        return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(vectors=item["vectors"], sparse_vectors=item["sparse"])), payload_schema=item["schema"])

    def create_payload_index(self, *, collection_name, field_name, field_schema, wait):
        assert wait is True
        self.collections[collection_name]["schema"][field_name] = field_schema

    def upsert(self, *, collection_name, points, wait):
        assert wait is True
        self.points[collection_name].update({str(point.id): dict(point.payload) for point in points})

    def retrieve(self, *, collection_name, ids, with_payload, with_vectors):
        return [SimpleNamespace(id=point_id, payload=self.points[collection_name][point_id]) for point_id in ids]

    def delete(self, **kwargs):
        pass

    def query_points(self, **kwargs):
        self.calls.append(kwargs)
        fields = {item.key: item.match.value for item in kwargs["query_filter"].must if hasattr(item.match, "value")}
        any_fields = {item.key: set(item.match.any) for item in kwargs["query_filter"].must if hasattr(item.match, "any")}
        result = [SimpleNamespace(id=key, score=0.8, payload=value) for key, value in self.points[kwargs["collection_name"]].items() if all(value.get(k) == v for k, v in fields.items()) and all(value.get(k) in values for k, values in any_fields.items())]
        return SimpleNamespace(points=result[:kwargs["limit"]])


def _point(collection=HYBRID_STUDENT_COLLECTION):
    return HybridLibraryVectorPoint(
        id=uuid4(), dense=(0.1,) * VECTOR_SIZE, sparse_indices=(3, 7), sparse_values=(0.2, 0.4),
        payload={
            "resource_id": str(uuid4()), "version_id": str(uuid4()), "text": "isolated study chunk",
            "text_digest": sha256(b"isolated study chunk").hexdigest(), "extraction_manifest_digest": "b" * 64,
            "index_profile": HYBRID_INDEX_PROFILE, "embedding_model": "bge-m3-hybrid-v1",
            "embedding_model_revision": "5617a9f61b028005a4858fdac845db406aefb181",
            "course_ref": "course/" + "c" * 64, "chapter_ref": "chapter/1", "chunk_index": 0, "page": None,
            "scope": "private" if collection == HYBRID_STUDENT_COLLECTION else "public",
            **({"owner_user_id": "student-a"} if collection == HYBRID_STUDENT_COLLECTION else {}),
        },
    )


def test_provision_creates_separate_named_vector_collections_and_indexes():
    client = _Qdrant(); store = LibraryHybridQdrantStore(client=client)
    store.provision()
    assert set(client.collections) == {HYBRID_UNIVERSITY_COLLECTION, HYBRID_STUDENT_COLLECTION}
    assert client.collections[HYBRID_UNIVERSITY_COLLECTION]["vectors"][HYBRID_DENSE_VECTOR].distance == Distance.COSINE
    assert HYBRID_SPARSE_VECTOR in client.collections[HYBRID_UNIVERSITY_COLLECTION]["sparse"]
    assert client.collections[HYBRID_STUDENT_COLLECTION]["schema"]["index_profile"] == PayloadSchemaType.KEYWORD
    store.verify_ready()


def test_upsert_and_search_keep_profile_owner_and_vector_kind_filters():
    client = _Qdrant(); store = LibraryHybridQdrantStore(client=client); store.provision(); point = _point()
    store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[point])
    hits = store.search_authorized_version(collection_name=HYBRID_STUDENT_COLLECTION, vector_name=HYBRID_SPARSE_VECTOR, version_id=UUID(point.payload["version_id"]), course_ref=point.payload["course_ref"], owner_user_id="student-a", sparse_indices=(3,), sparse_values=(0.2,), limit=5, timeout_seconds=4)
    assert [hit.id for hit in hits] == [point.id]
    assert client.calls[-1]["using"] == HYBRID_SPARSE_VECTOR
    assert {item.key: item.match.value for item in client.calls[-1]["query_filter"].must}["index_profile"] == HYBRID_INDEX_PROFILE
    with pytest.raises(HybridQdrantError, match="owner"):
        store.search_authorized_version(collection_name=HYBRID_STUDENT_COLLECTION, vector_name=HYBRID_DENSE_VECTOR, version_id=UUID(point.payload["version_id"]), course_ref=point.payload["course_ref"], dense_query=(0.1,) * VECTOR_SIZE, limit=5)


def test_upsert_rejects_invalid_sparse_and_profile_payloads():
    client = _Qdrant(); store = LibraryHybridQdrantStore(client=client); store.provision(); point = _point()
    with pytest.raises(HybridQdrantError, match="sparse indexes"):
        store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[HybridLibraryVectorPoint(point.id, point.dense, (7, 3), point.sparse_values, point.payload)])
    with pytest.raises(HybridQdrantError, match="profile"):
        store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[HybridLibraryVectorPoint(point.id, point.dense, point.sparse_indices, point.sparse_values, {**point.payload, "index_profile": "dense-v1"})])


def test_upsert_rejects_scope_owner_and_chunk_provenance_incompatible_with_collection():
    client = _Qdrant(); store = LibraryHybridQdrantStore(client=client); store.provision(); private = _point()
    with pytest.raises(HybridQdrantError, match="scope"):
        store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[HybridLibraryVectorPoint(private.id, private.dense, private.sparse_indices, private.sparse_values, {**private.payload, "scope": "public"})])
    public = _point(HYBRID_UNIVERSITY_COLLECTION)
    with pytest.raises(HybridQdrantError, match="owner"):
        store.upsert_verified(collection_name=HYBRID_UNIVERSITY_COLLECTION, points=[HybridLibraryVectorPoint(public.id, public.dense, public.sparse_indices, public.sparse_values, {**public.payload, "owner_user_id": "student-a"})])
    with pytest.raises(HybridQdrantError, match="chunk index"):
        store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[HybridLibraryVectorPoint(private.id, private.dense, private.sparse_indices, private.sparse_values, {**private.payload, "chunk_index": "0"})])
    with pytest.raises(HybridQdrantError, match="model provenance"):
        store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[HybridLibraryVectorPoint(private.id, private.dense, private.sparse_indices, private.sparse_values, {**private.payload, "embedding_model_revision": "0" * 40})])
    with pytest.raises(HybridQdrantError, match="text provenance"):
        store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[HybridLibraryVectorPoint(private.id, private.dense, private.sparse_indices, private.sparse_values, {**private.payload, "text": "changed"})])


def test_global_rrf_globally_ranks_both_collections_and_keeps_missing_raw_scores_none():
    public, private, dense_only = _point(HYBRID_UNIVERSITY_COLLECTION), _point(), _point(HYBRID_UNIVERSITY_COLLECTION)
    # Inputs are deliberately not pre-ranked. RRF must first form a global raw
    # ranking across physical collections, then retain absent representation
    # scores as None instead of inventing a zero similarity.
    dense = [
        HybridRawSearchHit(private.id, .8, private.payload, HYBRID_STUDENT_COLLECTION, HYBRID_DENSE_VECTOR),
        HybridRawSearchHit(public.id, .9, public.payload, HYBRID_UNIVERSITY_COLLECTION, HYBRID_DENSE_VECTOR),
        HybridRawSearchHit(dense_only.id, .7, dense_only.payload, HYBRID_UNIVERSITY_COLLECTION, HYBRID_DENSE_VECTOR),
    ]
    sparse = [
        HybridRawSearchHit(private.id, .7, private.payload, HYBRID_STUDENT_COLLECTION, HYBRID_SPARSE_VECTOR),
        HybridRawSearchHit(public.id, .8, public.payload, HYBRID_UNIVERSITY_COLLECTION, HYBRID_SPARSE_VECTOR),
    ]
    fused = fuse_global_rrf(dense_hits=dense, sparse_hits=sparse, limit=3, k=2)
    assert [item.id for item in fused] == [public.id, private.id, dense_only.id]
    assert fused[0].dense_score == .9 and fused[0].sparse_score == .8
    assert fused[0].fused_rank_score == pytest.approx(1.0)
    assert fused[-1].dense_score == .7 and fused[-1].sparse_score is None


def test_global_rrf_rejects_out_of_range_or_boolean_raw_scores() -> None:
    point = _point()
    for vector_name, score in (
        (HYBRID_DENSE_VECTOR, 1.01),
        (HYBRID_DENSE_VECTOR, -1.01),
        (HYBRID_DENSE_VECTOR, True),
        (HYBRID_SPARSE_VECTOR, -0.01),
        (HYBRID_SPARSE_VECTOR, True),
    ):
        hit = HybridRawSearchHit(point.id, score, point.payload, HYBRID_STUDENT_COLLECTION, vector_name)
        with pytest.raises(HybridQdrantError, match="score"):
            fuse_global_rrf(
                dense_hits=[hit] if vector_name == HYBRID_DENSE_VECTOR else [],
                sparse_hits=[hit] if vector_name == HYBRID_SPARSE_VECTOR else [],
                limit=1,
            )


def test_global_rrf_rejects_any_policy_other_than_fixed_k_two() -> None:
    point = _point()
    hit = HybridRawSearchHit(point.id, .9, point.payload, HYBRID_STUDENT_COLLECTION, HYBRID_DENSE_VECTOR)
    with pytest.raises(HybridQdrantError, match="limit"):
        fuse_global_rrf(dense_hits=[hit], sparse_hits=[], limit=1, k=1)


def test_global_rrf_rejects_nonfinite_score_and_collection_payload_mismatch():
    point = _point()
    invalid_score = HybridRawSearchHit(point.id, float("nan"), point.payload, HYBRID_STUDENT_COLLECTION, HYBRID_DENSE_VECTOR)
    with pytest.raises(HybridQdrantError, match="score"):
        fuse_global_rrf(dense_hits=[invalid_score], sparse_hits=[], limit=1)
    invalid_scope = HybridRawSearchHit(point.id, .9, {**point.payload, "scope": "public"}, HYBRID_STUDENT_COLLECTION, HYBRID_DENSE_VECTOR)
    with pytest.raises(HybridQdrantError, match="scope"):
        fuse_global_rrf(dense_hits=[invalid_scope], sparse_hits=[], limit=1)


def test_real_qdrant_memory_client_accepts_named_vectors_with_using_selector():
    from qdrant_client import QdrantClient

    class _MemoryStore(LibraryHybridQdrantStore):
        # qdrant-client local mode intentionally does not persist payload
        # indexes; production validation remains tested above with the exact
        # schema mock. This integration verifies its real named-vector query
        # signature rather than pretending local mode has server indexes.
        def _validate_indexes(self, _name, _indexes):
            return None

    store = _MemoryStore(client=QdrantClient(":memory:"))
    with pytest.warns(UserWarning, match="Payload indexes have no effect"):
        store.provision()
    point = _point()
    store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[point])
    version_id = UUID(point.payload["version_id"])
    dense = store.search_authorized_version(
        collection_name=HYBRID_STUDENT_COLLECTION, vector_name=HYBRID_DENSE_VECTOR,
        version_id=version_id, course_ref=point.payload["course_ref"], owner_user_id="student-a",
        dense_query=(0.1,) * VECTOR_SIZE, limit=1,
    )
    sparse = store.search_authorized_version(
        collection_name=HYBRID_STUDENT_COLLECTION, vector_name=HYBRID_SPARSE_VECTOR,
        version_id=version_id, course_ref=point.payload["course_ref"], owner_user_id="student-a",
        sparse_indices=(3,), sparse_values=(0.2,), limit=1,
    )
    assert [hit.id for hit in dense] == [point.id]
    assert [hit.id for hit in sparse] == [point.id]


def test_batched_authorized_version_search_uses_one_matchany_query_and_revalidates_resource():
    client = _Qdrant(); store = LibraryHybridQdrantStore(client=client); store.provision()
    first, second = _point(), _point()
    # Same selected course/owner, distinct authorized resources and versions.
    second = HybridLibraryVectorPoint(second.id, second.dense, second.sparse_indices, second.sparse_values, {**second.payload, "course_ref": first.payload["course_ref"], "owner_user_id": first.payload["owner_user_id"]})
    store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[first, second])
    hits = store.search_authorized_versions(
        collection_name=HYBRID_STUDENT_COLLECTION, vector_name=HYBRID_DENSE_VECTOR,
        authorized_versions={UUID(first.payload["version_id"]): UUID(first.payload["resource_id"]), UUID(second.payload["version_id"]): UUID(second.payload["resource_id"])},
        course_ref=first.payload["course_ref"], owner_user_id=first.payload["owner_user_id"],
        dense_query=(0.1,) * VECTOR_SIZE, limit=8, timeout_seconds=4,
    )
    assert {hit.id for hit in hits} == {first.id, second.id}
    assert len(client.calls) == 1
    matches = {item.key: item.match.any for item in client.calls[0]["query_filter"].must if hasattr(item.match, "any")}
    assert set(matches["version_id"]) == {first.payload["version_id"], second.payload["version_id"]}


# P0.6: the hybrid store used to build its own unbounded client.  D3: every
# knob comes from the one ``LibraryQdrantSettings`` the entry point passes.

import httpx

import scr.stores.library.qdrant as _qdrant_module
from scr.stores.library.qdrant import (
    LibraryQdrantError,
    LibraryQdrantSettings,
    SEARCH_PROFILE_LIVE,
    SEARCH_PROFILE_RECALL,
)


@pytest.fixture(autouse=True)
def forbid_qdrant_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """No real Qdrant (or any other host) may be reached by these contracts."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("HTTP must not run")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


class _RecordingClient:
    """Captures QdrantClient construction without opening a transport."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_hybrid_store_client_takes_url_key_and_bounded_timeout_from_its_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_qdrant_module, "QdrantClient", _RecordingClient)
    settings = LibraryQdrantSettings(url="http://qdrant.invalid:6333", api_key="env-key", timeout_seconds=37)
    kwargs = dict(LibraryHybridQdrantStore(settings=settings)._client.kwargs)
    assert kwargs.pop("limits").keepalive_expiry == settings.keepalive_expiry_seconds
    assert kwargs == {"url": "http://qdrant.invalid:6333", "api_key": "env-key", "timeout": 37}
    explicit = LibraryHybridQdrantStore(
        settings=settings, url="  http://other.invalid:6333  ", api_key="arg-key",
    )._client.kwargs
    assert explicit["url"] == "http://other.invalid:6333" and explicit["api_key"] == "arg-key"
    # Without settings the store reads the same environment names itself.
    monkeypatch.setenv("RAVEN_LIBRARY_QDRANT_URL", "http://env.invalid:6333")
    monkeypatch.setenv("QDRANT_TIMEOUT_SECONDS", "9")
    monkeypatch.delenv("RAVEN_LIBRARY_QDRANT_API_KEY", raising=False)
    from_env = dict(LibraryHybridQdrantStore()._client.kwargs)
    from_env.pop("limits")
    assert from_env == {"url": "http://env.invalid:6333", "api_key": None, "timeout": 9}


def test_missing_url_fails_with_the_hybrid_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_qdrant_module, "QdrantClient", _RecordingClient)
    with pytest.raises(HybridQdrantError, match="RAVEN_LIBRARY_QDRANT_URL is required"):
        LibraryHybridQdrantStore(settings=LibraryQdrantSettings(url="   "))
    # The hybrid error stays a LibraryQdrantError subclass for existing callers.
    assert issubclass(HybridQdrantError, LibraryQdrantError)


def test_close_releases_the_client_and_tolerates_a_fake_without_close() -> None:
    client = _RecordingClient()
    LibraryHybridQdrantStore(client=client).close()
    assert client.closed is True
    LibraryHybridQdrantStore(client=SimpleNamespace()).close()


def test_collection_guard_is_name_only_and_refuses_the_removed_dense_collections() -> None:
    class _Forbidden:
        def __getattr__(self, name):  # pragma: no cover - must never be reached
            raise AssertionError(f"collection guard must not call Qdrant ({name})")

    hybrid = LibraryHybridQdrantStore(client=_Forbidden())
    for removed in ("student_materials", "university_materials"):
        with pytest.raises(HybridQdrantError, match="unknown hybrid library collection"):
            hybrid._require_collection(removed)
    hybrid._require_collection(HYBRID_STUDENT_COLLECTION)


def test_verify_ready_stays_non_provisioning() -> None:
    class _Empty:
        def __init__(self) -> None:
            self.mutations: list[str] = []

        def get_collections(self):
            return SimpleNamespace(collections=[])

        def create_collection(self, **kwargs):
            self.mutations.append("create_collection")

        def create_payload_index(self, **kwargs):
            self.mutations.append("create_payload_index")

    client = _Empty()
    with pytest.raises(HybridQdrantError, match="not provisioned"):
        LibraryHybridQdrantStore(client=client).verify_ready()
    # The library worker (or qdrant-init), not the API path, creates collections.
    assert client.mutations == []


# ---------------------------------------------------------------------------
# P13: the hybrid dense tuning must be attached to the ``dense`` NAMED vector.
# Qdrant silently ignores a collection-level ``hnsw_config`` for a collection
# with named vectors, which is the easiest way to ship tuning that looks
# applied and does nothing.
# ---------------------------------------------------------------------------


def test_hybrid_dense_tuning_lands_on_the_named_vector_not_the_collection() -> None:
    client = _Qdrant()
    LibraryHybridQdrantStore(client=client, settings=LibraryQdrantSettings(scalar_quantization=True)).provision()

    for collection in (HYBRID_UNIVERSITY_COLLECTION, HYBRID_STUDENT_COLLECTION):
        item = client.collections[collection]
        dense = item["vectors"][HYBRID_DENSE_VECTOR]
        # The settings are on the named vector's own VectorParams.
        assert dense.hnsw_config is not None
        assert dense.hnsw_config.m == 16 and dense.hnsw_config.ef_construct == 100
        assert dense.quantization_config is not None
        # ...and NOT at collection level, where they would be a silent no-op.
        assert "hnsw_config" not in item["extra"]
        assert "quantization_config" not in item["extra"]
        # ``optimizers_config`` is genuinely collection-level and belongs there.
        assert item["optimizers"].default_segment_number == 2
        assert item["optimizers"].indexing_threshold == 20_000


def test_the_collection_shape_comes_only_from_the_passed_settings() -> None:
    settings = LibraryQdrantSettings(hnsw_m=24, hnsw_ef_construct=160, segments=5)
    client = _Qdrant()
    LibraryHybridQdrantStore(client=client, settings=settings).provision()
    for collection in (HYBRID_UNIVERSITY_COLLECTION, HYBRID_STUDENT_COLLECTION):
        assert client.collections[collection]["vectors"][HYBRID_DENSE_VECTOR] == settings.dense_vector_params()
        assert client.collections[collection]["optimizers"] == settings.optimizers_config()


def test_hybrid_sparse_index_residency_is_explicit_and_single_sourced() -> None:
    """Sparse has no HNSW graph; residency is its only resource lever."""

    client = _Qdrant()
    LibraryHybridQdrantStore(client=client, settings=LibraryQdrantSettings()).provision()
    assert client.collections[HYBRID_STUDENT_COLLECTION]["sparse"][HYBRID_SPARSE_VECTOR].index.on_disk is False

    moved = _Qdrant()
    LibraryHybridQdrantStore(client=moved, settings=LibraryQdrantSettings(sparse_on_disk=True)).provision()
    for collection in (HYBRID_UNIVERSITY_COLLECTION, HYBRID_STUDENT_COLLECTION):
        assert moved.collections[collection]["sparse"][HYBRID_SPARSE_VECTOR].index.on_disk is True


def test_hybrid_dense_queries_set_hnsw_ef_and_sparse_queries_do_not() -> None:
    client = _Qdrant()
    store = LibraryHybridQdrantStore(client=client)
    store.provision()
    point = _point()
    store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[point])
    common = {
        "collection_name": HYBRID_STUDENT_COLLECTION,
        "version_id": UUID(point.payload["version_id"]),
        "course_ref": point.payload["course_ref"],
        "owner_user_id": "student-a",
        "limit": 5,
    }

    store.search_authorized_version(vector_name=HYBRID_DENSE_VECTOR, dense_query=(0.1,) * VECTOR_SIZE, **common)
    dense_params = client.calls[-1]["search_params"]
    assert dense_params is not None and dense_params.hnsw_ef == LibraryQdrantSettings().hnsw_ef(SEARCH_PROFILE_LIVE)

    store.search_authorized_version(
        vector_name=HYBRID_SPARSE_VECTOR, sparse_indices=(3,), sparse_values=(0.2,), **common
    )
    # The sparse representation is an inverted index.  Sending it an hnsw_ef
    # would imply a graph that does not exist.
    assert client.calls[-1]["search_params"] is None

    store.search_authorized_versions(
        collection_name=HYBRID_STUDENT_COLLECTION, vector_name=HYBRID_DENSE_VECTOR,
        authorized_versions={UUID(point.payload["version_id"]): UUID(point.payload["resource_id"])},
        course_ref=point.payload["course_ref"], owner_user_id="student-a",
        dense_query=(0.1,) * VECTOR_SIZE, limit=5, search_profile=SEARCH_PROFILE_RECALL,
    )
    defaults = LibraryQdrantSettings()
    assert client.calls[-1]["search_params"].hnsw_ef == defaults.hnsw_ef(SEARCH_PROFILE_RECALL)
    assert defaults.hnsw_ef(SEARCH_PROFILE_LIVE) < defaults.hnsw_ef(SEARCH_PROFILE_RECALL)


def test_hybrid_batched_search_refuses_an_unknown_representation_before_io() -> None:
    class _Forbidden:
        def __getattr__(self, name):  # pragma: no cover - must never be reached
            raise AssertionError(f"an unknown representation must not reach Qdrant ({name})")

    store = LibraryHybridQdrantStore(client=_Forbidden())
    with pytest.raises(HybridQdrantError, match="hybrid query vector is invalid"):
        store.search_authorized_versions(
            collection_name=HYBRID_STUDENT_COLLECTION, vector_name="colbert",
            authorized_versions={uuid4(): uuid4()}, course_ref="course/x",
            owner_user_id="student-a", dense_query=(0.1,) * VECTOR_SIZE, limit=5,
        )


def test_hybrid_api_readiness_path_performs_zero_provisioning_calls() -> None:
    """P13 added create_collection arguments; the API still provisions nothing."""

    from scr.stores.library.hybrid_qdrant import _HYBRID_INDEXES
    from scr.stores.library.search_pipeline import HybridLibraryPipelineReadiness

    class _Provisioned:
        def __init__(self) -> None:
            self.mutations: list[str] = []

        def get_collections(self):
            return SimpleNamespace(collections=[SimpleNamespace(name=name) for name in _HYBRID_INDEXES])

        def get_collection(self, collection_name):
            return SimpleNamespace(
                config=SimpleNamespace(params=SimpleNamespace(
                    vectors={HYBRID_DENSE_VECTOR: SimpleNamespace(size=VECTOR_SIZE, distance=Distance.COSINE)},
                    sparse_vectors={HYBRID_SPARSE_VECTOR: object()},
                )),
                payload_schema=dict(_HYBRID_INDEXES[collection_name]),
            )

        def create_collection(self, **_kwargs):
            self.mutations.append("create_collection")

        def create_payload_index(self, **_kwargs):
            self.mutations.append("create_payload_index")

        def close(self) -> None:
            pass

    client = _Provisioned()

    class _Embedder:
        def validate_configuration(self) -> None:
            pass

        def close(self) -> None:
            pass

    readiness = HybridLibraryPipelineReadiness(
        qdrant=LibraryHybridQdrantStore(client=client), embedder=_Embedder()
    )
    readiness.check_ready()
    readiness.close()
    assert client.mutations == []


# M13 T18: the neighbour merge reads adjacent chunks with one filtered scroll.

from scr.stores.library.qdrant import LibraryAdjacentChunk  # noqa: E402


def _version_chunks(count: int, *, collection=HYBRID_STUDENT_COLLECTION):
    template = _point(collection)
    points = []
    for index in range(count):
        text = f"chunk {index} of one immutable extraction"
        points.append(HybridLibraryVectorPoint(
            uuid4(), template.dense, template.sparse_indices, template.sparse_values,
            {**template.payload, "chunk_index": index, "text": text,
             "text_digest": sha256(text.encode()).hexdigest()},
        ))
    return points


def test_adjacent_chunks_are_one_filtered_scroll_on_a_real_memory_client():
    from qdrant_client import QdrantClient

    class _MemoryStore(LibraryHybridQdrantStore):
        def _validate_indexes(self, _name, _indexes):
            return None

    import warnings

    store = _MemoryStore(client=QdrantClient(":memory:"))
    with warnings.catch_warnings():
        # Local mode warns once per process that payload indexes are inert.
        warnings.simplefilter("ignore", UserWarning)
        store.provision()
    chunks = _version_chunks(4)
    other_owner = HybridLibraryVectorPoint(
        uuid4(), chunks[0].dense, chunks[0].sparse_indices, chunks[0].sparse_values,
        {**chunks[2].payload, "owner_user_id": "student-b"},
    )
    other_version = _point()
    store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[*chunks, other_owner, other_version])
    payload = chunks[1].payload

    result = store.fetch_authorized_adjacent_chunks(
        collection_name=HYBRID_STUDENT_COLLECTION, version_id=UUID(payload["version_id"]),
        resource_id=UUID(payload["resource_id"]), course_ref=payload["course_ref"],
        extraction_manifest_digest=payload["extraction_manifest_digest"], neighbor_indexes=(2, 0),
        owner_user_id="student-a", timeout_seconds=5,
    )

    assert all(isinstance(item, LibraryAdjacentChunk) for item in result)
    assert [item.id for item in result] == [chunks[0].id, chunks[2].id]
    assert [item.payload["chunk_index"] for item in result] == [0, 2]
    assert {item.collection_name for item in result} == {HYBRID_STUDENT_COLLECTION}


class _ScrollQdrant(_Qdrant):
    def __init__(self, points=None):
        super().__init__()
        self.scrolls = []
        self.scroll_points = points or []

    def scroll(self, **kwargs):
        self.scrolls.append(kwargs)
        return self.scroll_points, None


def _fetch(store, payload, **overrides):
    arguments = dict(
        collection_name=HYBRID_STUDENT_COLLECTION, version_id=UUID(payload["version_id"]),
        resource_id=UUID(payload["resource_id"]), course_ref=payload["course_ref"],
        extraction_manifest_digest=payload["extraction_manifest_digest"], neighbor_indexes=(0, 2),
        owner_user_id="student-a", timeout_seconds=5,
    )
    arguments.update(overrides)
    return store.fetch_authorized_adjacent_chunks(**arguments)


def test_adjacent_scroll_filters_every_authorization_field_and_never_reads_vectors():
    client = _ScrollQdrant(); store = LibraryHybridQdrantStore(client=client); store.provision()
    payload = _version_chunks(3)[1].payload
    _fetch(store, payload)
    (call,) = client.scrolls
    assert call["with_vectors"] is False and call["limit"] == 2 and call["timeout"] == 5
    fields = {item.key: item.match.value for item in call["scroll_filter"].must if hasattr(item.match, "value")}
    anys = {item.key: list(item.match.any) for item in call["scroll_filter"].must if hasattr(item.match, "any")}
    assert fields == {
        "version_id": payload["version_id"], "resource_id": payload["resource_id"],
        "course_ref": payload["course_ref"], "index_profile": HYBRID_INDEX_PROFILE,
        "extraction_manifest_digest": payload["extraction_manifest_digest"], "owner_user_id": "student-a",
    }
    assert anys == {"chunk_index": [0, 2]}


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"neighbor_indexes": ()}, "neighbor indexes"),
        ({"neighbor_indexes": (0, 1, 2)}, "neighbor indexes"),
        ({"neighbor_indexes": (1, 1)}, "neighbor indexes"),
        ({"neighbor_indexes": (-1,)}, "neighbor indexes"),
        ({"neighbor_indexes": (True,)}, "neighbor indexes"),
        ({"extraction_manifest_digest": "x" * 64}, "manifest"),
        ({"owner_user_id": None}, "owner"),
        ({"collection_name": HYBRID_UNIVERSITY_COLLECTION}, "must not carry a private owner"),
        ({"collection_name": "student_materials"}, "unknown hybrid library collection"),
        ({"timeout_seconds": 121}, "timeout"),
    ],
)
def test_adjacent_scroll_refuses_an_unbounded_or_unauthorized_request_before_io(overrides, message):
    client = _ScrollQdrant(); store = LibraryHybridQdrantStore(client=client); store.provision()
    with pytest.raises(HybridQdrantError, match=message):
        _fetch(store, _version_chunks(3)[1].payload, **overrides)
    assert client.scrolls == []


@pytest.mark.parametrize(
    "mutation",
    [{"version_id": str(uuid4())}, {"chunk_index": 7}, {"owner_user_id": "student-b"},
     {"extraction_manifest_digest": "e" * 64}],
)
def test_adjacent_scroll_revalidates_every_returned_point(mutation):
    chunks = _version_chunks(3)
    returned = SimpleNamespace(id=str(chunks[0].id), payload={**chunks[0].payload, **mutation})
    client = _ScrollQdrant([returned]); store = LibraryHybridQdrantStore(client=client); store.provision()
    with pytest.raises(HybridQdrantError, match="crossed an authorization filter"):
        _fetch(store, chunks[1].payload)


# B1 (release 2026-11-08): a selection of more versions than one ``MatchAny``
# batch is queried batch by batch, and the merged top-k equals the top-k of
# one query over every version.

def _random_point(rng, *, course_ref, version_id, resource_id):
    vector = tuple(rng.uniform(-1.0, 1.0) for _ in range(VECTOR_SIZE))
    base = _point(HYBRID_UNIVERSITY_COLLECTION)
    return HybridLibraryVectorPoint(
        id=uuid4(), dense=vector, sparse_indices=(rng.randrange(1, 50), 60 + rng.randrange(1, 50)),
        sparse_values=(rng.uniform(0.1, 1.0), rng.uniform(0.1, 1.0)),
        payload={**base.payload, "course_ref": course_ref, "version_id": str(version_id),
                 "resource_id": str(resource_id)},
    )


@pytest.mark.parametrize("vector_name", [HYBRID_DENSE_VECTOR, HYBRID_SPARSE_VECTOR])
def test_batched_versions_merge_to_exactly_the_single_query_top_k(vector_name):
    import random
    from qdrant_client import QdrantClient

    class _MemoryStore(LibraryHybridQdrantStore):
        def _validate_indexes(self, _name, _indexes):
            return None

    rng = random.Random(1108)
    client = QdrantClient(":memory:")
    batched = _MemoryStore(client=client, version_batch_size=50)
    single = _MemoryStore(client=client, version_batch_size=1_000)
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # local mode keeps no payload index
        batched.provision()
    course = "course/" + "d" * 64
    versions = {uuid4(): uuid4() for _ in range(240)}
    points = [_random_point(rng, course_ref=course, version_id=v, resource_id=r) for v, r in versions.items()]
    for start in range(0, len(points), 16):
        batched.upsert_verified(collection_name=HYBRID_UNIVERSITY_COLLECTION, points=points[start:start + 16])
    query = dict(dense_query=tuple(rng.uniform(-1.0, 1.0) for _ in range(VECTOR_SIZE))) \
        if vector_name == HYBRID_DENSE_VECTOR else dict(sparse_indices=(3, 7, 64, 70), sparse_values=(0.5, 0.4, 0.3, 0.9))
    kwargs = dict(collection_name=HYBRID_UNIVERSITY_COLLECTION, vector_name=vector_name,
                  authorized_versions=versions, course_ref=course, limit=20, **query)
    merged = batched.search_authorized_versions(**kwargs)
    reference = single.search_authorized_versions(**kwargs)
    assert len(merged) == 20
    assert [hit.id for hit in merged] == [hit.id for hit in reference]
    assert [hit.score for hit in merged] == pytest.approx([hit.score for hit in reference])


def test_batched_search_sends_one_matchany_per_batch_and_accepts_more_than_one_hundred_versions():
    client = _Qdrant(); store = LibraryHybridQdrantStore(client=client, version_batch_size=50); store.provision()
    versions = {uuid4(): uuid4() for _ in range(120)}
    store.search_authorized_versions(
        collection_name=HYBRID_UNIVERSITY_COLLECTION, vector_name=HYBRID_DENSE_VECTOR,
        authorized_versions=versions, course_ref="course/" + "e" * 64,
        dense_query=(0.1,) * VECTOR_SIZE, limit=5,
    )
    batches = [next(item.match.any for item in call["query_filter"].must if item.key == "version_id")
               for call in client.calls]
    assert [len(batch) for batch in batches] == [50, 50, 20]
    assert set().union(*batches) == {str(version) for version in versions}


def test_version_batch_size_is_a_validated_setting(monkeypatch):
    from scr.stores.library.hybrid_qdrant import hybrid_version_batch_size_from_environment
    assert hybrid_version_batch_size_from_environment({}) == 500
    assert hybrid_version_batch_size_from_environment({"RAVEN_LIBRARY_QDRANT_VERSION_BATCH": "50"}) == 50
    for bad in ("49", "1001", "many"):
        with pytest.raises(ValueError, match="RAVEN_LIBRARY_QDRANT_VERSION_BATCH"):
            hybrid_version_batch_size_from_environment({"RAVEN_LIBRARY_QDRANT_VERSION_BATCH": bad})
    with pytest.raises(HybridQdrantError, match="version set is invalid"):
        LibraryHybridQdrantStore(client=_Qdrant()).search_authorized_versions(
            collection_name=HYBRID_UNIVERSITY_COLLECTION, vector_name=HYBRID_DENSE_VECTOR,
            authorized_versions={uuid4(): uuid4() for _ in range(5_001)}, course_ref="course/x",
            dense_query=(0.1,) * VECTOR_SIZE, limit=5,
        )


def test_resume_reads_back_only_the_points_that_exist_with_validated_payloads():
    """B12: ``retrieve_payloads`` names the points an earlier attempt wrote."""
    class _Retrieving(_Qdrant):
        def retrieve(self, *, collection_name, ids, with_payload, with_vectors):  # Qdrant omits unknown ids
            known = self.points[collection_name]
            return [SimpleNamespace(id=point_id, payload=known[point_id]) for point_id in ids if point_id in known]

    client = _Retrieving(); store = LibraryHybridQdrantStore(client=client); store.provision()
    point = _point()
    store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[point])
    missing = uuid4()
    found = store.retrieve_payloads(collection_name=HYBRID_STUDENT_COLLECTION, point_ids=[point.id, missing])
    assert set(found) == {point.id} and found[point.id]["text_digest"] == point.payload["text_digest"]
    client.points[HYBRID_STUDENT_COLLECTION][str(point.id)]["text"] = "tampered"
    with pytest.raises(HybridQdrantError, match="text provenance"):
        store.retrieve_payloads(collection_name=HYBRID_STUDENT_COLLECTION, point_ids=[point.id])


def test_excluded_page_kinds_become_one_must_not_and_old_points_still_match():
    """B14: ``page_kind`` in the excluded set is left out; a pre-B14 point has none and stays."""
    from qdrant_client import QdrantClient
    import warnings

    class _MemoryStore(LibraryHybridQdrantStore):
        def _validate_indexes(self, _name, _indexes):
            return None

    store = _MemoryStore(client=QdrantClient(":memory:"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        store.provision()
    course = "course/" + "f" * 64
    versions, points = {}, []
    for kind in ("toc", "body", None):
        base = _point(HYBRID_UNIVERSITY_COLLECTION)
        payload = {**base.payload, "course_ref": course, **({"page_kind": kind} if kind else {})}
        versions[UUID(payload["version_id"])] = UUID(payload["resource_id"])
        points.append(HybridLibraryVectorPoint(base.id, base.dense, base.sparse_indices, base.sparse_values, payload))
    store.upsert_verified(collection_name=HYBRID_UNIVERSITY_COLLECTION, points=points)
    kwargs = dict(collection_name=HYBRID_UNIVERSITY_COLLECTION, vector_name=HYBRID_DENSE_VECTOR,
                  authorized_versions=versions, course_ref=course, dense_query=(0.1,) * VECTOR_SIZE, limit=10)
    assert len(store.search_authorized_versions(**kwargs)) == 3
    kept = store.search_authorized_versions(**kwargs, excluded_page_kinds=("cover", "toc"))
    assert {hit.payload.get("page_kind") for hit in kept} == {"body", None}


# Plan 2026-11-11 wave 2.2d: every seed's neighbours in one ID ``retrieve``.

from scr.stores.library.hybrid_qdrant import hybrid_point_id  # noqa: E402
from scr.stores.library.qdrant import AdjacentRequest  # noqa: E402


def _deterministic_version(count: int, *, version_id=None):
    chunks = _version_chunks(count)
    version = version_id or uuid4()
    return [
        HybridLibraryVectorPoint(
            hybrid_point_id(collection_name=HYBRID_STUDENT_COLLECTION, version_id=version, chunk_index=index),
            chunk.dense, chunk.sparse_indices, chunk.sparse_values, {**chunk.payload, "version_id": str(version)},
        )
        for index, chunk in enumerate(chunks)
    ]


def _request(payload, indexes, owner="student-a"):
    return AdjacentRequest(
        version_id=UUID(payload["version_id"]), resource_id=UUID(payload["resource_id"]),
        course_ref=payload["course_ref"], extraction_manifest_digest=payload["extraction_manifest_digest"],
        neighbor_indexes=indexes, owner_user_id=owner,
    )


def test_one_id_retrieve_returns_exactly_what_the_filtered_scroll_returns():
    from qdrant_client import QdrantClient
    import warnings

    class _MemoryStore(LibraryHybridQdrantStore):
        def _validate_indexes(self, _name, _indexes):
            return None

    store = _MemoryStore(client=QdrantClient(":memory:"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        store.provision()
    first, second = _deterministic_version(5), _deterministic_version(3)
    store.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[*first, *second])
    requests = [_request(first[1].payload, (0, 2)), _request(second[2].payload, (1,)),
                _request(first[4].payload, (3,))]

    batched = store.fetch_authorized_adjacent_points(
        collection_name=HYBRID_STUDENT_COLLECTION, requests=requests, timeout_seconds=5,
    )
    one_by_one = [
        store.fetch_authorized_adjacent_chunks(
            collection_name=HYBRID_STUDENT_COLLECTION, version_id=r.version_id, resource_id=r.resource_id,
            course_ref=r.course_ref, extraction_manifest_digest=r.extraction_manifest_digest,
            neighbor_indexes=r.neighbor_indexes, owner_user_id=r.owner_user_id, timeout_seconds=5,
        )
        for r in requests
    ]
    assert [[(c.id, c.payload) for c in hits] for hits in batched] == [[(c.id, c.payload) for c in hits] for hits in one_by_one]
    assert [[c.payload["chunk_index"] for c in hits] for hits in batched] == [[0, 2], [1], [3]]


class _RetrieveQdrant(_Qdrant):
    def __init__(self, points):
        super().__init__()
        self.retrieves = []
        self.returned = points

    def retrieve(self, **kwargs):
        self.retrieves.append(kwargs)
        return self.returned


@pytest.mark.parametrize(
    "mutation",
    [{"version_id": str(uuid4())}, {"chunk_index": 2}, {"owner_user_id": "student-b"},
     {"extraction_manifest_digest": "e" * 64}, {"resource_id": str(uuid4())}],
)
def test_the_id_retrieve_revalidates_every_point_and_never_reads_vectors(mutation):
    chunks = _deterministic_version(3)
    returned = SimpleNamespace(id=str(chunks[0].id), payload={**chunks[0].payload, **mutation})
    client = _RetrieveQdrant([returned]); store = LibraryHybridQdrantStore(client=client); store.provision()
    with pytest.raises(HybridQdrantError, match="crossed an authorization filter"):
        store.fetch_authorized_adjacent_points(
            collection_name=HYBRID_STUDENT_COLLECTION, requests=[_request(chunks[1].payload, (0,))], timeout_seconds=5,
        )
    (call,) = client.retrieves
    assert call["with_vectors"] is False and call["timeout"] == 5
    assert call["ids"] == [str(chunks[0].id)]


def test_the_id_retrieve_refuses_a_point_it_did_not_ask_for_and_overlapping_requests():
    chunks = _deterministic_version(3)
    stranger = SimpleNamespace(id=str(uuid4()), payload=dict(chunks[0].payload))
    client = _RetrieveQdrant([stranger]); store = LibraryHybridQdrantStore(client=client); store.provision()
    with pytest.raises(HybridQdrantError, match="response is invalid"):
        store.fetch_authorized_adjacent_points(
            collection_name=HYBRID_STUDENT_COLLECTION, requests=[_request(chunks[1].payload, (0,))],
        )
    with pytest.raises(HybridQdrantError, match="overlap"):
        store.fetch_authorized_adjacent_points(
            collection_name=HYBRID_STUDENT_COLLECTION,
            requests=[_request(chunks[1].payload, (0, 2)), _request(chunks[1].payload, (2,))],
        )
    with pytest.raises(HybridQdrantError, match="owner"):
        store.fetch_authorized_adjacent_points(
            collection_name=HYBRID_STUDENT_COLLECTION, requests=[_request(chunks[1].payload, (0,), owner=None)],
        )


def test_one_batched_qdrant_call_returns_exactly_each_single_search():
    """Plan 2026-11-11 wave 2.2b: dense and sparse, several texts, version batches, one round trip."""

    import random
    import warnings
    from qdrant_client import QdrantClient

    class _MemoryStore(LibraryHybridQdrantStore):
        def _validate_indexes(self, _name, _indexes):
            return None

    class _CountingClient(QdrantClient):
        batch_calls = 0
        single_calls = 0

        def query_batch_points(self, *args, **kwargs):
            type(self).batch_calls += 1
            return super().query_batch_points(*args, **kwargs)

        def query_points(self, *args, **kwargs):
            type(self).single_calls += 1
            return super().query_points(*args, **kwargs)

    rng = random.Random(1111)
    client = _CountingClient(":memory:")
    store = _MemoryStore(client=client, version_batch_size=50)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        store.provision()
    course = "course/" + "f" * 64
    versions = {uuid4(): uuid4() for _ in range(120)}
    points = [_random_point(rng, course_ref=course, version_id=v, resource_id=r) for v, r in versions.items()]
    for start in range(0, len(points), 16):
        store.upsert_verified(collection_name=HYBRID_UNIVERSITY_COLLECTION, points=points[start:start + 16])
    searches = []
    for _ in range(3):
        searches.append(dict(collection_name=HYBRID_UNIVERSITY_COLLECTION, vector_name=HYBRID_DENSE_VECTOR,
                             authorized_versions=versions, course_ref=course, limit=20,
                             dense_query=tuple(rng.uniform(-1.0, 1.0) for _ in range(VECTOR_SIZE)),
                             excluded_page_kinds=("cover",)))
        searches.append(dict(collection_name=HYBRID_UNIVERSITY_COLLECTION, vector_name=HYBRID_SPARSE_VECTOR,
                             authorized_versions=versions, course_ref=course, limit=20,
                             sparse_indices=(rng.randrange(1, 50), 70), sparse_values=(0.5, 0.9)))
    singles = [store.search_authorized_versions(**search, timeout_seconds=5) for search in searches]
    single_calls = _CountingClient.single_calls
    many = store.search_authorized_versions_many(searches=searches, timeout_seconds=5)

    assert _CountingClient.batch_calls == 1 and _CountingClient.single_calls == single_calls
    assert [[(hit.id, hit.vector_name) for hit in hits] for hits in many] == \
        [[(hit.id, hit.vector_name) for hit in hits] for hits in singles]
    for got, want in zip(many, singles):
        assert [hit.score for hit in got] == pytest.approx([hit.score for hit in want])
    assert all(hits for hits in many) and len(many[0]) == 20


def test_a_batched_search_revalidates_every_point_like_a_single_search():
    chunks = _version_chunks(1, collection=HYBRID_UNIVERSITY_COLLECTION)
    payload = {**chunks[0].payload, "course_ref": "course/other"}

    class _BatchQdrant(_Qdrant):
        def query_batch_points(self, **kwargs):
            return [SimpleNamespace(points=[SimpleNamespace(id=str(uuid4()), score=0.5, payload=payload)])
                    for _ in kwargs["requests"]]

    store = LibraryHybridQdrantStore(client=_BatchQdrant()); store.provision()
    version = UUID(chunks[0].payload["version_id"])
    with pytest.raises(HybridQdrantError, match="crossed an authorization filter"):
        store.search_authorized_versions_many(searches=[dict(
            collection_name=HYBRID_UNIVERSITY_COLLECTION, vector_name=HYBRID_DENSE_VECTOR,
            authorized_versions={version: UUID(chunks[0].payload["resource_id"])},
            course_ref=chunks[0].payload["course_ref"], limit=5, dense_query=(0.1,) * VECTOR_SIZE,
        )])


def test_search_stops_when_deadline_expires_between_version_batches(monkeypatch):
    import scr.stores.library.hybrid_qdrant as module

    times = iter((0.0, 0.0, 2.0))
    monkeypatch.setattr(module, "monotonic", lambda: next(times), raising=False)
    client = _Qdrant()
    store = LibraryHybridQdrantStore(client=client, version_batch_size=50)
    store.provision()
    with pytest.raises(TimeoutError):
        store.search_authorized_versions(
            collection_name=HYBRID_UNIVERSITY_COLLECTION, vector_name=HYBRID_DENSE_VECTOR,
            authorized_versions={uuid4(): uuid4() for _ in range(51)},
            course_ref="course/" + "e" * 64, dense_query=(0.1,) * VECTOR_SIZE,
            limit=5, timeout_seconds=1,
        )
    assert len(client.calls) == 1


def test_many_search_stops_when_deadline_expires_between_collections(monkeypatch):
    import scr.stores.library.hybrid_qdrant as module

    times = iter((0.0, 0.0, 2.0))
    monkeypatch.setattr(module, "monotonic", lambda: next(times), raising=False)

    class Client(_Qdrant):
        def query_batch_points(self, **kwargs):
            self.calls.append(kwargs)
            return [SimpleNamespace(points=[]) for _ in kwargs["requests"]]

    client = Client()
    store = LibraryHybridQdrantStore(client=client)
    common = dict(vector_name=HYBRID_DENSE_VECTOR, authorized_versions={uuid4(): uuid4()},
                  course_ref="course/" + "e" * 64, dense_query=(0.1,) * VECTOR_SIZE, limit=5)
    with pytest.raises(TimeoutError):
        store.search_authorized_versions_many(searches=[
            dict(common, collection_name=HYBRID_UNIVERSITY_COLLECTION),
            dict(common, collection_name=HYBRID_STUDENT_COLLECTION, owner_user_id="student"),
        ], timeout_seconds=1)
    assert len(client.calls) == 1
