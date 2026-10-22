"""Security properties against real Qdrant local mode, no authorization mocks."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from contracts.assistant_v2.models import PrivateTuple, TupleFilter
from scr.stores.library.qdrant_boundary import QdrantBoundary
from scr.stores.library.tuple_schema import PAYLOAD_FIELDS, RetrievalRefused, tuple_tag
from test.scr.stores.library.v2_support import SCHEMA, VECTOR, index, point, resource, scope


@pytest.mark.parametrize("method", ["search", "scroll", "count", "absence_count"])
@pytest.mark.parametrize("bad_scope", [None, {}, {"resource_id": "resource-one"}, object()])
def test_every_content_read_refuses_missing_or_partial_tuple_before_transport(method, bad_scope):
    boundary = QdrantBoundary(client=object(), schema=SCHEMA)
    with pytest.raises(RetrievalRefused, match="complete_tuple_filter_required"):
        getattr(boundary, method)(collection=SCHEMA.collection("academic"), scope=bad_scope)


@pytest.mark.parametrize("hybrid,vector_name", [(False, "dense"), (True, "dense"), (True, "sparse")])
def test_search_has_no_cross_tenant_semester_placement_course_or_version_results(hybrid, vector_name):
    boundary, _ = index()
    wanted = resource()
    foreign = [
        resource(site="other.invalid"),
        resource(semester_id="semester-two"),
        resource(placement_id="placement-two"),
        resource(course_id="course-two"),
        resource(resource_version=2),
        resource(lesson_id="lesson-two"),
        resource(resource_id="resource-two"),
    ]
    for item in [wanted, *foreign]:
        boundary.upsert_readback(collection=SCHEMA.collection("academic", hybrid=hybrid), scope=scope(item, site=item.site), points=[point(item)], hybrid=hybrid)
    hits = boundary.search(
        collection=SCHEMA.collection("academic", hybrid=hybrid), scope=scope(wanted), dense=VECTOR, sparse_indices=(3,), sparse_values=(0.5,), hybrid=hybrid, vector_name=vector_name
    )
    assert [h.resource for h in hits] == [wanted]
    assert set(hits[0].__dict__) == {"chunk_id", "score", "resource", "chunk_index", "chunk_digest", "collection"}


def test_or_of_complete_tuples_does_not_admit_a_cartesian_combination():
    boundary, _ = index()
    a = resource(resource_id="a", lesson_id="lesson-a", semester_id="semester-a")
    b = resource(resource_id="b", lesson_id="lesson-b", semester_id="semester-b")
    crossed = resource(resource_id="a", lesson_id="lesson-b", semester_id="semester-a")
    for item in (a, b, crossed):
        boundary.upsert_readback(collection=SCHEMA.collection("academic"), scope=scope(item), points=[point(item)])
    hits = boundary.search(collection=SCHEMA.collection("academic"), scope=scope(a, b), dense=VECTOR)
    assert {h.resource.resource_id for h in hits} == {"a", "b"}
    assert all(h.resource in (a, b) for h in hits)


def test_private_owner_is_bound_into_opaque_tag():
    boundary, _ = index()
    a = PrivateTuple(site="test.invalid", owner_pseudonym="owner-test", resource_id="upload", resource_version=1)
    b = a.model_copy(update={"owner_pseudonym": "owner-other"})
    for item in (a, b):
        boundary.upsert_readback(collection=SCHEMA.collection("private"), scope=scope(item, owner=item.owner_pseudonym), points=[point(item)])
    hits = boundary.search(collection=SCHEMA.collection("private"), scope=scope(a), dense=VECTOR)
    assert [h.resource for h in hits] == [a]
    assert tuple_tag(a) != tuple_tag(b)
    assert "owner-test" not in repr(point(a).payload)


@pytest.mark.parametrize("field", ["text", "source_name", "owner_user_id", "email", "resource_title", "course_id", "owner_pseudonym"])
def test_payload_extra_text_pii_and_unreviewed_fields_are_refused(field):
    boundary, _ = index()
    p = point()
    p = replace(p, payload={**p.payload, field: "TEST-CANARY"})
    assert set(point().payload) == PAYLOAD_FIELDS
    with pytest.raises(RetrievalRefused, match="payload_schema_invalid"):
        boundary.upsert_readback(collection=SCHEMA.collection("academic"), scope=scope(), points=[p])


@pytest.mark.parametrize("method", ["search", "scroll"])
def test_untrusted_qdrant_reply_is_revalidated_even_if_server_ignored_filter(method):
    p = point(resource(semester_id="other"))
    reply = SimpleNamespace(id=p.id, payload=p.payload, score=0.8)
    client = SimpleNamespace(query_points=lambda **_: SimpleNamespace(points=[reply]), scroll=lambda **_: ([reply], None))
    boundary = QdrantBoundary(client=client, schema=SCHEMA)
    kwargs = {"dense": VECTOR} if method == "search" else {}
    with pytest.raises(RetrievalRefused, match="tuple_filter_crossed"):
        getattr(boundary, method)(collection=SCHEMA.collection("academic"), scope=scope(), **kwargs)


def test_same_dimension_with_different_model_or_tokenizer_is_a_different_collection():
    for changed in (replace(SCHEMA, model_digest="c" * 64), replace(SCHEMA, tokenizer_digest="d" * 64), replace(SCHEMA, normalization="none")):
        assert changed.collection("academic") != SCHEMA.collection("academic")
        boundary = QdrantBoundary(client=object(), schema=SCHEMA)
        with pytest.raises(RetrievalRefused, match="collection_tuple_mismatch"):
            boundary.search(collection=changed.collection("academic"), scope=scope(), dense=VECTOR)


def test_read_identity_cannot_write_or_provision():
    boundary = QdrantBoundary(client=object(), schema=SCHEMA)
    for invoke in (lambda: boundary.provision(), lambda: boundary.upsert_readback(collection="x", scope=scope(), points=[]), lambda: boundary.delete(collection="x", scope=scope())):
        with pytest.raises(RetrievalRefused, match="writer_required"):
            invoke()


def test_constructed_incomplete_contract_object_and_mutated_scope_are_refused():
    for s in (TupleFilter.model_construct(site="test.invalid", owner_pseudonym="owner-test", any_of=[]), scope()):
        s.any_of.clear()
        with pytest.raises(RetrievalRefused, match="complete_tuple_filter_required"):
            QdrantBoundary(client=object(), schema=SCHEMA).scroll(collection=SCHEMA.collection("academic"), scope=s)


def test_readback_requires_complete_exact_payload():
    boundary, client = index()
    original = client.scroll

    def corrupted(**kwargs):
        records, offset = original(**kwargs)
        records[0].payload["chunk_digest"] = "f" * 64
        return records, offset

    client.scroll = corrupted
    with pytest.raises(RetrievalRefused, match="write_readback_failed"):
        boundary.upsert_readback(collection=SCHEMA.collection("academic"), scope=scope(), points=[point()])


def test_remote_readiness_requires_all_payload_indexes_and_tenant_tag_without_provisioning():
    from qdrant_client.models import Distance, KeywordIndexParams, PayloadIndexInfo, PayloadSchemaType, VectorParams

    fields = {
        field: PayloadIndexInfo(
            data_type=PayloadSchemaType.INTEGER if field in {"version_id", "chunk_index"} else PayloadSchemaType.KEYWORD,
            points=0,
            params=KeywordIndexParams(type="keyword", is_tenant=True) if field == "tenant" else None,
        )
        for field in PAYLOAD_FIELDS
    }
    info = SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(vectors=VectorParams(size=1024, distance=Distance.COSINE))), payload_schema=fields)
    boundary = QdrantBoundary(client=SimpleNamespace(get_collection=lambda _: info), schema=SCHEMA)
    boundary.verify_ready(SCHEMA.collection("academic"))
    fields["semester"] = PayloadIndexInfo(data_type=PayloadSchemaType.INTEGER, points=0)
    with pytest.raises(RetrievalRefused, match="payload_index_incompatible"):
        boundary.verify_ready(SCHEMA.collection("academic"))
    fields["semester"] = PayloadIndexInfo(data_type=PayloadSchemaType.KEYWORD, points=0)
    fields["tenant"] = PayloadIndexInfo(data_type=PayloadSchemaType.KEYWORD, points=0)
    with pytest.raises(RetrievalRefused, match="tenant_index_required"):
        boundary.verify_ready(SCHEMA.collection("academic"))


def test_unknown_and_dimension_only_schemas_cannot_pass_readiness():
    from qdrant_client.models import Distance, VectorParams

    info = SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(vectors=VectorParams(size=16, distance=Distance.COSINE))), payload_schema={})
    boundary = QdrantBoundary(client=SimpleNamespace(get_collection=lambda _: info), schema=SCHEMA)
    with pytest.raises(RetrievalRefused, match="collection_schema_incompatible"):
        boundary.verify_ready(SCHEMA.collection("academic"))
    with pytest.raises(RetrievalRefused, match="collection_invalid"):
        boundary.verify_ready("legacy-collection")
