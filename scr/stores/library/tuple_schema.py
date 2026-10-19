"""Assistant-v2 derived index schema. SQL/native tuples remain authoritative."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from typing import Mapping
from uuid import NAMESPACE_URL, uuid5

from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

from contracts.assistant_v2.models import AcademicTuple, PrivateTuple, ResourceTuple, TupleFilter
from contracts.assistant_v2.rules import canonical_json


class RetrievalRefused(ValueError):
    """Stable, content-free refusal; never include inputs in errors."""


PAYLOAD_FIELDS = frozenset({"tenant", "resource_id", "version_id", "lesson_id", "placement", "semester", "visibility", "chunk_index", "chunk_digest"})


def digest(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise RetrievalRefused("digest_invalid")
    return value


def checked_scope(scope: TupleFilter | None) -> TupleFilter:
    if not isinstance(scope, TupleFilter):
        raise RetrievalRefused("complete_tuple_filter_required")
    # Revalidate even model_construct / model_copy inputs. Nested objects and
    # lists are mutable despite frozen=True in the wire contract.
    try:
        return TupleFilter.model_validate(scope.model_dump(mode="json"))
    except ValueError:
        raise RetrievalRefused("complete_tuple_filter_required") from None


def tuple_tag(resource: ResourceTuple) -> str:
    """Opaque placement tag binds ALL fields, including course/private owner.

    This projection avoids adding course/owner fields to the nine-field payload.
    Changing any tuple field changes the tag; no Cartesian field expansion.
    """
    if not isinstance(resource, (AcademicTuple, PrivateTuple)):
        raise RetrievalRefused("complete_resource_tuple_required")
    try:
        validated = type(resource).model_validate(resource.model_dump(mode="json"))
    except ValueError:
        raise RetrievalRefused("complete_resource_tuple_required") from None
    return hashlib.sha256(canonical_json(validated.model_dump(mode="json"))).hexdigest()


def tuple_payload(resource: ResourceTuple) -> dict:
    academic = isinstance(resource, AcademicTuple)
    return {
        "tenant": resource.site,
        "resource_id": resource.resource_id,
        "version_id": resource.resource_version,
        "lesson_id": resource.lesson_id if academic else "private",
        "placement": tuple_tag(resource),
        "semester": resource.semester_id if academic else "private",
        "visibility": resource.kind,
    }


def chunk_payload(resource: ResourceTuple, *, chunk_index: int, chunk_digest: str) -> dict:
    if type(chunk_index) is not int or chunk_index < 0:
        raise RetrievalRefused("chunk_index_invalid")
    return {**tuple_payload(resource), "chunk_index": chunk_index, "chunk_digest": digest(chunk_digest)}


def validate_payload(payload: Mapping, scope: TupleFilter) -> ResourceTuple:
    scope = checked_scope(scope)
    if set(payload) != PAYLOAD_FIELDS or type(payload.get("chunk_index")) is not int or payload["chunk_index"] < 0:
        raise RetrievalRefused("payload_schema_invalid")
    digest(payload["chunk_digest"])
    if type(payload["version_id"]) is not int:
        raise RetrievalRefused("payload_schema_invalid")
    for resource in scope.any_of:
        if all(payload.get(k) == v for k, v in tuple_payload(resource).items()):
            return resource
    raise RetrievalRefused("tuple_filter_crossed")


def mandatory_filter(scope: TupleFilter, *, indexes: tuple[int, ...] | None = None) -> Filter:
    scope = checked_scope(scope)
    clauses = [Filter(must=[FieldCondition(key=k, match=MatchValue(value=v)) for k, v in tuple_payload(t).items()]) for t in scope.any_of]
    must = [Filter(should=clauses)]
    if indexes is not None:
        if not indexes or len(indexes) > 100 or any(type(i) is not int or i < 0 for i in indexes):
            raise RetrievalRefused("chunk_index_invalid")
        must.append(FieldCondition(key="chunk_index", match=MatchAny(any=list(indexes))))
    return Filter(must=must)


def chunk_id(resource: ResourceTuple, index: int) -> str:
    if type(index) is not int or index < 0:
        raise RetrievalRefused("chunk_index_invalid")
    return str(uuid5(NAMESPACE_URL, "assistant-v2:" + tuple_tag(resource) + ":" + str(index)))


@dataclass(frozen=True)
class EmbeddingSchema:
    model_digest: str
    tokenizer_digest: str
    normalization: str = "l2"
    dimension: int = 1024
    version: str = "v2"

    def __post_init__(self):
        digest(self.model_digest)
        digest(self.tokenizer_digest)
        if self.normalization not in {"l2", "none"} or self.dimension != 1024 or self.version != "v2":
            raise RetrievalRefused("embedding_schema_invalid")

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(canonical_json([self.version, self.model_digest, self.tokenizer_digest, self.normalization, self.dimension])).hexdigest()

    def collection(self, kind: str, *, hybrid: bool = False) -> str:
        if kind not in {"academic", "private"}:
            raise RetrievalRefused("collection_invalid")
        return f"assistant_{kind}_{'hybrid' if hybrid else 'dense'}_{self.version}_{self.fingerprint}"

    def validate_collection(self, name: str, scope: TupleFilter, *, hybrid: bool) -> None:
        scope = checked_scope(scope)
        if any(self.collection(t.kind, hybrid=hybrid) != name for t in scope.any_of):
            raise RetrievalRefused("collection_tuple_mismatch")

    def vector(self, values) -> list[float]:
        if len(values) != self.dimension or any(type(x) not in {int, float} or not math.isfinite(x) for x in values):
            raise RetrievalRefused("vector_invalid")
        return [float(x) for x in values]


def single_scope(scope: TupleFilter, resource: ResourceTuple) -> TupleFilter:
    scope = checked_scope(scope)
    if resource not in scope.any_of:
        raise RetrievalRefused("tuple_filter_crossed")
    return TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=[resource])


def check_embedding_pins(embeddings, schema):
    pins = getattr(embeddings, "pins", None)
    if (
        getattr(embeddings, "model_digest", None) != schema.model_digest
        or getattr(embeddings, "tokenizer_digest", None) != schema.tokenizer_digest
        or getattr(pins, "normalization", None) != schema.normalization
        or getattr(pins, "dimension", None) != schema.dimension
    ):
        raise RetrievalRefused("embedding_pins_incompatible")
