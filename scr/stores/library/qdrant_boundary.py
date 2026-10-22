"""The ONLY Qdrant transport boundary; no unfiltered content read exists.

Readers receive read-only Qdrant credentials. Only MediatedWriter receives a
writer boundary. No ambient legacy Qdrant key or client fallback is accepted.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping

from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    HasIdCondition,
    KeywordIndexParams,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    SparseVector,
    SparseVectorParams,
    VectorParams,
)

from contracts.assistant_v2.models import ResourceTuple, TupleFilter

from .tuple_schema import PAYLOAD_FIELDS, EmbeddingSchema, RetrievalRefused, checked_scope, chunk_id, digest, mandatory_filter, single_scope, validate_payload


@dataclass(frozen=True)
class Candidate:
    chunk_id: str
    score: float | None
    resource: ResourceTuple
    chunk_index: int
    chunk_digest: str
    collection: str


@dataclass(frozen=True)
class IndexPoint:
    id: str
    payload: Mapping
    dense: tuple[float, ...]
    sparse_indices: tuple[int, ...] = ()
    sparse_values: tuple[float, ...] = ()


class QdrantBoundary:
    def __init__(self, *, client, schema: EmbeddingSchema, writable: bool = False):
        self.__transport = client
        self.schema = schema
        self.__writable = writable

    def schema_boundary(self, schema):
        self._write_only()
        return QdrantBoundary(client=self.__transport, schema=schema, writable=True)

    def collection_names(self):
        self._write_only()
        return self.list_collections()

    def list_collections(self) -> set[str]:
        """Read inventory names only; no payloads, vectors or authorization grants."""
        return {entry.name for entry in self.__transport.get_collections().collections}

    def close(self):
        self.__transport.close()

    def _write_only(self):
        if not self.__writable:
            raise RetrievalRefused("writer_required")

    def provision(self, *, hybrid: bool = False):
        self._write_only()
        for kind in ("academic", "private"):
            name = self.schema.collection(kind, hybrid=hybrid)
            if not self.__transport.collection_exists(name):
                dense = VectorParams(size=self.schema.dimension, distance=Distance.COSINE)
                self.__transport.create_collection(
                    collection_name=name,
                    vectors_config={"dense": dense} if hybrid else dense,
                    **({"sparse_vectors_config": {"sparse": SparseVectorParams()}} if hybrid else {}),
                )
            self._validate_vectors(name, hybrid=hybrid)
            existing = self.__transport.get_collection(name).payload_schema
            for field in sorted(PAYLOAD_FIELDS):
                if field in existing:
                    continue  # Incompatible existing indexes fail validation, never overwrite.
                self.__transport.create_payload_index(
                    collection_name=name, field_name=field, field_schema=KeywordIndexParams(type="keyword", is_tenant=True) if field == "tenant" else self._index_type(field), wait=True
                )
            self.verify_ready(name, hybrid=hybrid)

    def verify_ready(self, collection: str, *, hybrid: bool = False):
        self._validate_vectors(collection, hybrid=hybrid)
        self._validate_indexes(self.__transport.get_collection(collection))

    @staticmethod
    def _index_type(field):
        return PayloadSchemaType.INTEGER if field in {"version_id", "chunk_index"} else PayloadSchemaType.KEYWORD

    def _validate_indexes(self, info):
        for field in PAYLOAD_FIELDS:
            index = info.payload_schema.get(field)
            if getattr(index, "data_type", None) != self._index_type(field):
                raise RetrievalRefused("payload_index_incompatible")
            if field == "tenant" and getattr(getattr(index, "params", None), "is_tenant", False) is not True:
                raise RetrievalRefused("tenant_index_required")

    def _validate_vectors(self, collection: str, *, hybrid: bool):
        if collection not in {self.schema.collection(k, hybrid=hybrid) for k in ("academic", "private")}:
            raise RetrievalRefused("collection_invalid")
        info = self.__transport.get_collection(collection)
        vectors = info.config.params.vectors
        vector = vectors.get("dense") if hybrid and isinstance(vectors, dict) else vectors
        if getattr(vector, "size", None) != self.schema.dimension or getattr(vector, "distance", None) != Distance.COSINE:
            raise RetrievalRefused("collection_schema_incompatible")
        if hybrid and "sparse" not in (info.config.params.sparse_vectors or {}):
            raise RetrievalRefused("collection_schema_incompatible")

    @staticmethod
    def _sparse(indices, values):
        if (
            len(indices) != len(values)
            or list(indices) != sorted(set(indices))
            or any(type(i) is not int or i < 0 or i > 2**32 - 1 for i in indices)
            or any(type(v) not in {int, float} or not math.isfinite(v) or v < 0 for v in values)
        ):
            raise RetrievalRefused("sparse_vector_invalid")
        return SparseVector(indices=list(indices), values=list(values))

    def _candidates(self, points, *, scope, collection, scored):
        result = []
        seen = set()
        for point in points:
            payload = dict(point.payload or {})
            resource = validate_payload(payload, scope)
            expected = chunk_id(resource, payload["chunk_index"])
            if str(point.id) != expected or expected in seen:
                raise RetrievalRefused("chunk_identity_invalid")
            seen.add(expected)
            score = point.score if scored else None
            if scored and (type(score) not in {int, float} or not math.isfinite(score)):
                raise RetrievalRefused("score_invalid")
            result.append(Candidate(expected, score, resource, payload["chunk_index"], payload["chunk_digest"], collection))
        return result

    def search(self, *, collection: str, scope: TupleFilter = None, dense=(), sparse_indices=(), sparse_values=(), vector_name: str = "dense", hybrid=False, limit=20, indexes=None):
        scope = checked_scope(scope)
        self.schema.validate_collection(collection, scope, hybrid=hybrid)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise RetrievalRefused("limit_invalid")
        if vector_name == "sparse" and hybrid:
            query = self._sparse(sparse_indices, sparse_values)
        elif vector_name == "dense":
            query = self.schema.vector(dense)
        else:
            raise RetrievalRefused("vector_name_invalid")
        response = self.__transport.query_points(
            collection_name=collection,
            query=query,
            query_filter=mandatory_filter(scope, indexes=indexes),
            limit=limit,
            with_payload=True,
            with_vectors=False,
            timeout=15,
            **({"using": vector_name} if hybrid else {}),
        )
        if len(response.points) > limit:
            raise RetrievalRefused("response_limit_invalid")
        return self._candidates(response.points, scope=scope, collection=collection, scored=True)

    def scroll(self, *, collection: str, scope: TupleFilter = None, hybrid=False, indexes=None, limit=100, offset=None):
        scope = checked_scope(scope)
        self.schema.validate_collection(collection, scope, hybrid=hybrid)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise RetrievalRefused("limit_invalid")
        points, next_offset = self.__transport.scroll(
            collection_name=collection, scroll_filter=mandatory_filter(scope, indexes=indexes), with_payload=True, with_vectors=False, limit=limit, offset=offset, timeout=15
        )
        if len(points) > limit:
            raise RetrievalRefused("response_limit_invalid")
        return self._candidates(points, scope=scope, collection=collection, scored=False), next_offset

    def count(self, *, collection: str, scope: TupleFilter = None, hybrid=False):
        scope = checked_scope(scope)
        self.schema.validate_collection(collection, scope, hybrid=hybrid)
        return self.__transport.count(collection_name=collection, count_filter=mandatory_filter(scope), exact=True).count

    def absence_count(self, *, collection: str, scope: TupleFilter = None, hybrid=False):
        """Metadata-only DELETE proof across kinds/versions; never reads content.

        Normal count/search/scroll retain their complete tuple filters. Absence
        must also detect orphan points in the other kind or an older version.
        """
        scope = checked_scope(scope)
        if len(scope.any_of) != 1 or collection not in {self.schema.collection(kind, hybrid=hybrid) for kind in ('academic', 'private')}:
            raise RetrievalRefused('absence_scope_invalid')
        resource = scope.any_of[0]
        result = self.__transport.count(collection_name=collection, exact=True, count_filter=Filter(must=[
            FieldCondition(key='tenant', match=MatchValue(value=scope.site)),
            FieldCondition(key='resource_id', match=MatchValue(value=resource.resource_id))])).count
        if type(result) is not int or result < 0:
            raise RetrievalRefused('absence_count_invalid')
        return result

    def neighbors(self, *, seed: Candidate, scope: TupleFilter = None, hybrid=False):
        scope = checked_scope(scope)
        if not isinstance(seed, Candidate) or seed.chunk_id != chunk_id(seed.resource, seed.chunk_index):
            raise RetrievalRefused("neighbor_seed_invalid")
        digest(seed.chunk_digest)
        subset = single_scope(scope, seed.resource)
        indexes = tuple(i for i in (seed.chunk_index - 1, seed.chunk_index + 1) if i >= 0)
        candidates, _ = self.scroll(collection=seed.collection, scope=subset, hybrid=hybrid, indexes=indexes, limit=len(indexes))
        return candidates

    def upsert_readback(self, *, collection, scope, points, hybrid=False):
        """Writer calls once per batch while its durable write slot is held."""
        self._write_only()
        scope = checked_scope(scope)
        self.schema.validate_collection(collection, scope, hybrid=hybrid)
        if not points or len(points) > 64 or len({p.id for p in points}) != len(points):
            raise RetrievalRefused("write_batch_invalid")
        structs = []
        for point in points:
            resource = validate_payload(point.payload, scope)
            if point.id != chunk_id(resource, point.payload["chunk_index"]):
                raise RetrievalRefused("chunk_identity_invalid")
            vector = self.schema.vector(point.dense)
            if hybrid:
                vector = {"dense": vector, "sparse": self._sparse(point.sparse_indices, point.sparse_values)}
            structs.append(PointStruct(id=point.id, payload=dict(point.payload), vector=vector))
        self.__transport.upsert(collection_name=collection, points=structs, wait=True)
        ids = [p.id for p in points]
        read_filter = mandatory_filter(scope)
        read_filter.must.append(HasIdCondition(has_id=ids))
        # readback is itself tuple filtered, unlike retrieve(ids=...) in v1.
        received, _ = self.__transport.scroll(collection_name=collection, scroll_filter=read_filter, with_payload=True, with_vectors=False, limit=len(ids), timeout=15)
        self._candidates(received, scope=scope, collection=collection, scored=False)
        if {str(p.id): dict(p.payload or {}) for p in received} != {p.id: dict(p.payload) for p in points}:
            raise RetrievalRefused("write_readback_failed")

    def delete(self, *, collection, scope, hybrid=False):
        self._write_only()
        scope = checked_scope(scope)
        self.schema.validate_collection(collection, scope, hybrid=hybrid)
        self.__transport.delete(collection_name=collection, points_selector=FilterSelector(filter=mandatory_filter(scope)), wait=True)
