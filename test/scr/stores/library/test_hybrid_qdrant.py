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


# P0.6: the hybrid store used to build its own unbounded client.  These
# contracts pin the bounded-timeout source and the shared, non-provisioning
# helpers so the two stores cannot drift apart again.

import httpx

import scr.helper as _helper
import scr.stores.library.qdrant as _dense_module
from scr.stores.library.qdrant import (
    LibraryQdrantError,
    LibraryQdrantStore,
    STUDENT_COLLECTION,
    build_library_qdrant_client,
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

    instances: list[dict] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        type(self).instances.append(kwargs)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def recorded_clients(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    _RecordingClient.instances = []
    monkeypatch.setattr(_dense_module, "QdrantClient", _RecordingClient)
    monkeypatch.setenv("RAVEN_LIBRARY_QDRANT_URL", "http://qdrant.invalid:6333")
    monkeypatch.delenv("RAVEN_LIBRARY_QDRANT_API_KEY", raising=False)
    return _RecordingClient.instances


def test_hybrid_store_client_timeout_is_bounded_and_shares_the_dense_source(
    recorded_clients: list[dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    hybrid_kwargs = LibraryHybridQdrantStore()._client.kwargs
    timeout = hybrid_kwargs["timeout"]
    assert timeout is not None and isinstance(timeout, int) and timeout > 0
    # The one source of truth: scr.helper's QDRANT_TIMEOUT_SECONDS, which the
    # dense store already used.
    assert timeout == _helper.QDRANT_TIMEOUT_SECONDS == _dense_module.QDRANT_TIMEOUT_SECONDS
    assert hybrid_kwargs["timeout"] == LibraryQdrantStore()._client.kwargs["timeout"]

    # Re-pointing the single source moves both stores together; a second
    # independent default would leave one of them behind.
    monkeypatch.setattr(_dense_module, "QDRANT_TIMEOUT_SECONDS", 37)
    assert LibraryHybridQdrantStore()._client.kwargs["timeout"] == 37
    assert LibraryQdrantStore()._client.kwargs["timeout"] == 37


def test_both_stores_resolve_url_and_api_key_through_the_one_shared_builder(
    recorded_clients: list[dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAVEN_LIBRARY_QDRANT_API_KEY", "env-key")
    dense = LibraryQdrantStore()._client.kwargs
    hybrid = LibraryHybridQdrantStore()._client.kwargs
    assert dense == hybrid
    assert dense["url"] == "http://qdrant.invalid:6333"
    assert dense["api_key"] == "env-key"
    explicit = LibraryHybridQdrantStore(url="  http://other.invalid:6333  ", api_key="arg-key")._client.kwargs
    assert explicit["url"] == "http://other.invalid:6333" and explicit["api_key"] == "arg-key"
    assert build_library_qdrant_client().kwargs == dense


def test_missing_url_fails_identically_for_both_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_dense_module, "QdrantClient", _RecordingClient)
    monkeypatch.setenv("RAVEN_LIBRARY_QDRANT_URL", "   ")
    with pytest.raises(HybridQdrantError, match="RAVEN_LIBRARY_QDRANT_URL is required"):
        LibraryHybridQdrantStore()
    with pytest.raises(LibraryQdrantError, match="RAVEN_LIBRARY_QDRANT_URL is required"):
        LibraryQdrantStore()
    # The hybrid error stays a LibraryQdrantError subclass for existing callers.
    assert issubclass(HybridQdrantError, LibraryQdrantError)


def test_shared_close_helper_behaves_identically_for_both_stores() -> None:
    dense_client, hybrid_client = _RecordingClient(), _RecordingClient()
    LibraryQdrantStore(client=dense_client).close()
    LibraryHybridQdrantStore(client=hybrid_client).close()
    assert dense_client.closed is True and hybrid_client.closed is True
    # A fixture client without close() must not raise in either store.
    LibraryQdrantStore(client=SimpleNamespace()).close()
    LibraryHybridQdrantStore(client=SimpleNamespace()).close()


def test_shared_collection_guard_is_name_only_and_never_provisions() -> None:
    class _Forbidden:
        def __getattr__(self, name):  # pragma: no cover - must never be reached
            raise AssertionError(f"collection guard must not call Qdrant ({name})")

    dense = LibraryQdrantStore(client=_Forbidden())
    hybrid = LibraryHybridQdrantStore(client=_Forbidden())
    with pytest.raises(LibraryQdrantError, match="unknown library collection"):
        dense._require_collection(HYBRID_STUDENT_COLLECTION)
    with pytest.raises(HybridQdrantError, match="unknown hybrid library collection"):
        hybrid._require_collection(STUDENT_COLLECTION)
    # Each store accepts only its own physical registry, with no I/O at all.
    dense._require_collection(STUDENT_COLLECTION)
    hybrid._require_collection(HYBRID_STUDENT_COLLECTION)


def test_verify_ready_stays_non_provisioning_for_both_stores() -> None:
    class _Empty:
        def __init__(self) -> None:
            self.mutations: list[str] = []

        def get_collections(self):
            return SimpleNamespace(collections=[])

        def create_collection(self, **kwargs):
            self.mutations.append("create_collection")

        def create_payload_index(self, **kwargs):
            self.mutations.append("create_payload_index")

    dense_client, hybrid_client = _Empty(), _Empty()
    with pytest.raises(LibraryQdrantError, match="not provisioned"):
        LibraryQdrantStore(client=dense_client).verify_ready()
    with pytest.raises(HybridQdrantError, match="not provisioned"):
        LibraryHybridQdrantStore(client=hybrid_client).verify_ready()
    # The library worker, not the API path, creates collections at startup.
    assert dense_client.mutations == [] and hybrid_client.mutations == []


# ---------------------------------------------------------------------------
# P13: the hybrid dense tuning must be attached to the ``dense`` NAMED vector.
# Qdrant silently ignores a collection-level ``hnsw_config`` for a collection
# with named vectors, which is the easiest way to ship tuning that looks
# applied and does nothing.
# ---------------------------------------------------------------------------

import scr.stores.library.qdrant as _tuning
from scr.stores.library.qdrant import (
    SEARCH_PROFILE_LIVE,
    SEARCH_PROFILE_RECALL,
    library_hnsw_ef,
)


def test_hybrid_dense_tuning_lands_on_the_named_vector_not_the_collection() -> None:
    monkey = pytest.MonkeyPatch()
    monkey.setenv("RAVEN_LIBRARY_QDRANT_SCALAR_QUANTIZATION", "true")
    try:
        client = _Qdrant()
        LibraryHybridQdrantStore(client=client).provision()
    finally:
        monkey.undo()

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


def test_hybrid_dense_vector_params_are_the_same_object_shape_as_the_dense_store() -> None:
    """One source: the hybrid store must not grow its own tuning defaults."""

    class _DenseQdrant(_Qdrant):
        """The dense store creates an unnamed vector and no sparse config."""

        def create_collection(self, *, collection_name, vectors_config, **extra):
            self.collections[collection_name] = {
                "vectors": vectors_config, "sparse": {}, "schema": {},
                "optimizers": extra.get("optimizers_config"), "extra": extra,
            }
            self.points[collection_name] = {}

        def get_collection(self, collection_name):
            item = self.collections[collection_name]
            return SimpleNamespace(
                config=SimpleNamespace(params=SimpleNamespace(vectors=item["vectors"])),
                payload_schema=item["schema"],
            )

    hybrid_client, dense_client = _Qdrant(), _DenseQdrant()
    LibraryHybridQdrantStore(client=hybrid_client).provision()
    LibraryQdrantStore(client=dense_client).provision()
    hybrid_dense = hybrid_client.collections[HYBRID_STUDENT_COLLECTION]["vectors"][HYBRID_DENSE_VECTOR]
    plain_dense = dense_client.collections[STUDENT_COLLECTION]["vectors"]
    assert hybrid_dense == plain_dense
    assert (
        hybrid_client.collections[HYBRID_STUDENT_COLLECTION]["optimizers"]
        == dense_client.collections[STUDENT_COLLECTION]["optimizers"]
    )


def test_hybrid_sparse_index_residency_is_explicit_and_single_sourced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sparse has no HNSW graph; residency is its only resource lever."""

    monkeypatch.delenv("RAVEN_LIBRARY_QDRANT_SPARSE_ON_DISK", raising=False)
    client = _Qdrant()
    LibraryHybridQdrantStore(client=client).provision()
    assert client.collections[HYBRID_STUDENT_COLLECTION]["sparse"][HYBRID_SPARSE_VECTOR].index.on_disk is False

    monkeypatch.setenv("RAVEN_LIBRARY_QDRANT_SPARSE_ON_DISK", "true")
    moved = _Qdrant()
    LibraryHybridQdrantStore(client=moved).provision()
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
    assert dense_params is not None and dense_params.hnsw_ef == library_hnsw_ef(SEARCH_PROFILE_LIVE)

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
    assert client.calls[-1]["search_params"].hnsw_ef == library_hnsw_ef(SEARCH_PROFILE_RECALL)
    assert library_hnsw_ef(SEARCH_PROFILE_LIVE) < library_hnsw_ef(SEARCH_PROFILE_RECALL)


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
