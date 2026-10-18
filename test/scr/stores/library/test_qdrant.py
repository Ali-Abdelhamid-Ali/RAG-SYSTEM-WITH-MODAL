"""Exact storage contracts for the versioned library Qdrant adapter."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from qdrant_client.models import PayloadSchemaType

import scr.stores.library.qdrant as qdrant_module
from scr.stores.library.qdrant import (
    STUDENT_COLLECTION,
    VECTOR_SIZE,
    LibraryQdrantError,
    LibraryQdrantStore,
    LibraryVectorPoint,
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


# ---------------------------------------------------------------------------
# P13: explicit HNSW / optimizer / quantization contracts and the per-path
# search-time sweep.  Before P13 the collections ran on implicit Qdrant
# defaults and no call site set ``SearchParams`` at all.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('method,kwargs', [
    ('provision',{}), ('verify_ready',{}),
    ('upsert_verified',{'collection_name':STUDENT_COLLECTION,'points':[]}),
    ('delete_version',{'collection_name':STUDENT_COLLECTION,'version_id':UUID(int=1)}),
    ('search_authorized_version',{'collection_name':STUDENT_COLLECTION,'version_id':UUID(int=1),'course_ref':'course', 'query_vector':(0.1,)*1024,'limit':1,'owner_user_id':'owner-test'}),
    ('search_authorized_adjacent_chunks',{'collection_name':STUDENT_COLLECTION,'version_id':UUID(int=1),'resource_id':UUID(int=2),'course_ref':'course', 'extraction_manifest_digest':'a'*64,'neighbor_indexes':(0,2),'query_vector':(0.1,)*1024,'owner_user_id':'owner-test'}),
])
def test_retired_version_course_only_dense_operations_refused_before_any_io(method,kwargs):
    class NoIO:
        def __getattr__(self,name): pytest.fail('retired operation attempted Qdrant I/O')
    with pytest.raises(LibraryQdrantError,match='legacy_index_retired'):
        getattr(LibraryQdrantStore(client=NoIO()),method)(**kwargs)


def test_retired_ambient_qdrant_credentials_cannot_construct_a_runtime_client(monkeypatch):
    monkeypatch.setenv('RAVEN_LIBRARY_QDRANT_API_KEY','TEST-RETIRED-KEY')
    with pytest.raises(LibraryQdrantError,match='legacy_index_retired'):
        qdrant_module.build_library_qdrant_client()
