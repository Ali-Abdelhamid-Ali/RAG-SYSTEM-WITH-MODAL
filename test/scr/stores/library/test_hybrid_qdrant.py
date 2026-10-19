"""Unit contracts for isolated hybrid named-vector storage."""

from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest

import scr.stores.library.qdrant as _dense_module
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
from scr.stores.library.qdrant import (
    STUDENT_COLLECTION,
    VECTOR_SIZE,
    LibraryQdrantError,
    LibraryQdrantStore,
)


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


# P0.6: the hybrid store used to build its own unbounded client.  These
# contracts pin the bounded-timeout source and the shared, non-provisioning
# helpers so the two stores cannot drift apart again.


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


# ---------------------------------------------------------------------------
# P13: the hybrid dense tuning must be attached to the ``dense`` NAMED vector.
# Qdrant silently ignores a collection-level ``hnsw_config`` for a collection
# with named vectors, which is the easiest way to ship tuning that looks
# applied and does nothing.
# ---------------------------------------------------------------------------


# M13 T18: the neighbour merge reads adjacent chunks with one filtered scroll.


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


@pytest.mark.parametrize('method,kwargs', [
    ('provision',{}), ('verify_ready',{}),
    ('upsert_verified',{'collection_name':HYBRID_STUDENT_COLLECTION,'points':[]}),
    ('delete_version',{'collection_name':HYBRID_STUDENT_COLLECTION,'version_id':UUID(int=1)}),
    ('search_authorized_version',{'collection_name':HYBRID_STUDENT_COLLECTION,'vector_name':'dense','version_id':UUID(int=1),'course_ref':'course','limit':1,'dense_query':(0.1,)*1024}),
    ('search_authorized_versions',{'collection_name':HYBRID_STUDENT_COLLECTION,'vector_name':'sparse','authorized_versions':{UUID(int=1):UUID(int=2)},'course_ref':'course','limit':1,'sparse_indices':(1,),'sparse_values':(0.5,)}),
    ('fetch_authorized_adjacent_chunks',{'collection_name':HYBRID_STUDENT_COLLECTION,'version_id':UUID(int=1),'resource_id':UUID(int=2),'course_ref':'course','extraction_manifest_digest':'a'*64,'neighbor_indexes':(0,2)}),
])
def test_retired_hybrid_search_scroll_and_unmediated_writes_refused_before_io(method,kwargs):
    class NoIO:
        def __getattr__(self,name): pytest.fail('retired operation attempted Qdrant I/O')
    with pytest.raises(HybridQdrantError,match='legacy_index_retired'):
        getattr(LibraryHybridQdrantStore(client=NoIO()),method)(**kwargs)
