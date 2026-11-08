"""Qdrant payload version 2: the LMS placement and display titles (M13, T8).

``scr/stores/library/pipeline.py`` stamps ``lesson_ref``, ``component``,
``resource_title``, ``lesson_title`` and ``course_title`` on every new hybrid
point (the only profile since release track D1); ``hybrid_qdrant.py`` indexes
``lesson_ref`` and ``component`` on the university collection and validates
the five fields (through ``qdrant.validate_lms_payload_fields``) when present.  Version-1 points, which lack them, must stay readable.
"""
from __future__ import annotations

import warnings
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from qdrant_client.models import PayloadSchemaType

from scr.stores.library import hybrid_qdrant
from scr.stores.library.contracts import ClaimedIndexContext
from scr.stores.library.hybrid_qdrant import (
    HYBRID_DENSE_VECTOR,
    HYBRID_SPARSE_VECTOR,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridQdrantError,
    LibraryHybridQdrantStore,
)
from scr.stores.library.pipeline import (
    LMS_PAYLOAD_FIELDS,
    PAYLOAD_VERSION,
    LibraryExtractedChunk,
    build_hybrid_vector_points,
)
from scr.stores.library.qdrant import VECTOR_SIZE, LibraryQdrantError, validate_lms_payload_fields

MANIFEST = '{"format":"synthetic"}'


def _context(*, lms: bool = True) -> ClaimedIndexContext:
    base = ClaimedIndexContext(
        job_id=uuid4(), lease_fence=1, resource_id=uuid4(), version_id=uuid4(),
        scope="public" if lms else "private", owner_user_id=None if lms else "student@example.invalid",
        course_ref="lms-course/" + "c" * 64, chapter_ref="oph/ch1", version_number=1,
        original_relative_path="public/a/b/notes.txt", original_digest="", source_name="notes.txt",
        source_media_type="text/html", source_kind="file", source_url=None, extracted_text=None,
        text_digest=None, extraction_manifest=None, index_profile="hybrid-v1",
        # ``core.get_claimed_index_context`` gives a private upload no title.
        resource_title="Lecture 1 notes" if lms else None,
    )
    if not lms:
        return base
    return replace(base, lesson_ref="oph/ch1/l1", component="notes", lesson_title="القرنية Cornea", course_title="Ophthalmology")


def _chunks() -> list[LibraryExtractedChunk]:
    return [LibraryExtractedChunk(index=0, text="The cornea is avascular.", page=None, pages=(), source_spans=())]


def _hybrid_points(context: ClaimedIndexContext):
    embedding = SimpleNamespace(dense=(0.25,) * VECTOR_SIZE, sparse_indices=(3,), sparse_values=(0.5,))
    return build_hybrid_vector_points(context=context, chunks=_chunks(), embeddings=[embedding], extraction_manifest=MANIFEST)


def test_the_payload_version_moved_to_two_with_exactly_five_new_fields() -> None:
    assert PAYLOAD_VERSION == 2
    assert LMS_PAYLOAD_FIELDS == ("lesson_ref", "component", "resource_title", "lesson_title", "course_title")


def test_an_lms_point_carries_its_placement_and_display_titles() -> None:
    collection, points = _hybrid_points(_context())
    assert collection == HYBRID_UNIVERSITY_COLLECTION
    payload = points[0].payload
    assert payload["payload_version"] == 2
    assert {name: payload[name] for name in LMS_PAYLOAD_FIELDS} == {
        "lesson_ref": "oph/ch1/l1", "component": "notes", "resource_title": "Lecture 1 notes",
        "lesson_title": "القرنية Cornea", "course_title": "Ophthalmology",
    }
    assert "owner_user_id" not in payload


def test_an_upload_point_carries_the_keys_with_no_lms_placement() -> None:
    collection, points = _hybrid_points(_context(lms=False))
    assert collection == HYBRID_STUDENT_COLLECTION
    payload = points[0].payload
    assert payload["payload_version"] == 2
    assert {name: payload[name] for name in LMS_PAYLOAD_FIELDS} == {
        "lesson_ref": None, "component": None, "resource_title": None, "lesson_title": None, "course_title": None,
    }


def test_lesson_and_component_are_keyword_indexed_on_the_university_collection_only() -> None:
    for indexes, university, student in (
        (hybrid_qdrant._HYBRID_INDEXES, HYBRID_UNIVERSITY_COLLECTION, HYBRID_STUDENT_COLLECTION),
    ):
        assert indexes[university]["lesson_ref"] == PayloadSchemaType.KEYWORD
        assert indexes[university]["component"] == PayloadSchemaType.KEYWORD
        assert {"lesson_ref", "component"}.isdisjoint(indexes[student])
        # The display titles are never filters, so never indexed.
        assert {"resource_title", "lesson_title", "course_title"}.isdisjoint(indexes[university])


class _SchemaOnlyClient:
    """Existing collections that predate payload version 2 (no new indexes)."""

    def __init__(self, store_indexes: dict[str, dict[str, PayloadSchemaType]], vectors) -> None:
        self.schema = {
            name: {field: kind for field, kind in fields.items() if field not in {"lesson_ref", "component"}}
            for name, fields in store_indexes.items()
        }
        self.vectors = vectors
        self.created: list[tuple[str, str]] = []

    def get_collections(self):
        return SimpleNamespace(collections=[SimpleNamespace(name=name) for name in self.schema])

    def get_collection(self, name):
        return SimpleNamespace(config=SimpleNamespace(params=self.vectors(name)), payload_schema=self.schema[name])

    def create_payload_index(self, *, collection_name, field_name, field_schema, wait):
        assert wait is True
        self.schema[collection_name][field_name] = field_schema
        self.created.append((collection_name, field_name))


def test_provision_adds_only_the_two_new_indexes_to_existing_hybrid_collections() -> None:
    client = _SchemaOnlyClient(hybrid_qdrant._HYBRID_INDEXES, lambda _name: None)
    store = LibraryHybridQdrantStore(client=client)
    # Collection vector validation is out of scope here: only the index step.
    store._validate_collection = lambda _name: None  # type: ignore[method-assign]
    with pytest.raises(LibraryQdrantError):
        store.verify_ready()
    store.provision()
    assert sorted(client.created) == [(HYBRID_UNIVERSITY_COLLECTION, "component"), (HYBRID_UNIVERSITY_COLLECTION, "lesson_ref")]
    store.verify_ready()


def _memory_store():
    from qdrant_client import QdrantClient

    class _Hybrid(LibraryHybridQdrantStore):
        # Local mode keeps no payload indexes (see test_hybrid_qdrant.py).
        def _validate_indexes(self, _name, _indexes):
            return None

    hybrid = _Hybrid(client=QdrantClient(":memory:"))
    with warnings.catch_warnings():
        # "Payload indexes have no effect in the local Qdrant" (once per process).
        warnings.simplefilter("ignore", UserWarning)
        hybrid.provision()
    return hybrid


def _version_one(payload: dict[str, object]) -> dict[str, object]:
    old = {name: value for name, value in payload.items() if name not in LMS_PAYLOAD_FIELDS}
    old["payload_version"] = 1
    return old


@pytest.mark.parametrize("version", [2, 1], ids=["v2", "v1-backward-compatible"])
def test_version_one_and_two_points_round_trip_and_are_searchable(version: int) -> None:
    hybrid_store = _memory_store()
    context = _context()
    hybrid_collection, hybrid_points = _hybrid_points(context)
    if version == 1:
        hybrid_points = [replace(point, payload=_version_one(point.payload)) for point in hybrid_points]
    hybrid_store.upsert_verified(collection_name=hybrid_collection, points=hybrid_points)

    hybrid_hits = hybrid_store.search_authorized_version(
        collection_name=hybrid_collection, vector_name=HYBRID_SPARSE_VECTOR, version_id=context.version_id,
        course_ref=context.course_ref, sparse_indices=(3,), sparse_values=(0.5,), limit=1,
    )
    dense_dense = hybrid_store.search_authorized_version(
        collection_name=hybrid_collection, vector_name=HYBRID_DENSE_VECTOR, version_id=context.version_id,
        course_ref=context.course_ref, dense_query=(0.25,) * VECTOR_SIZE, limit=1,
    )
    for hits in (hybrid_hits, dense_dense):
        assert len(hits) == 1
        payload = hits[0].payload
        assert payload["payload_version"] == version
        assert payload.get("lesson_ref") == ("oph/ch1/l1" if version == 2 else None)
        assert payload.get("course_title") == ("Ophthalmology" if version == 2 else None)
        assert UUID(payload["version_id"]) == context.version_id


@pytest.mark.parametrize("field, value", [
    ("lesson_ref", ""), ("lesson_ref", "x" * 256), ("component", 7), ("component", "x" * 25),
    # Outside the closed vocabulary the database CHECK holds.
    ("component", "video"), ("component", "Notes"),
    ("resource_title", "  "), ("lesson_title", ["Cornea"]), ("course_title", "x" * 513),
])
def test_a_malformed_lms_field_is_refused_on_write_and_on_read(field, value) -> None:
    hybrid_store = _memory_store()
    hybrid_collection, hybrid_points = _hybrid_points(_context())
    bad_hybrid = [replace(point, payload={**point.payload, field: value}) for point in hybrid_points]
    with pytest.raises(LibraryQdrantError, match=field):
        validate_lms_payload_fields(bad_hybrid[0].payload)
    with pytest.raises(HybridQdrantError, match=field):
        hybrid_store.upsert_verified(collection_name=hybrid_collection, points=bad_hybrid)
    with pytest.raises(HybridQdrantError, match=field):
        LibraryHybridQdrantStore._validate_payload(bad_hybrid[0].payload, collection_name=hybrid_collection)


@pytest.mark.parametrize("field, value", [
    ("lesson_ref", "oph/ch1/l1"), ("component", "notes"), ("resource_title", "My notes"), ("lesson_title", "Cornea"),
])
def test_a_private_point_carrying_an_lms_placement_or_title_is_refused(field, value) -> None:
    hybrid_store = _memory_store()
    hybrid_collection, hybrid_points = _hybrid_points(_context(lms=False))
    assert hybrid_collection == HYBRID_STUDENT_COLLECTION
    bad_hybrid = [replace(point, payload={**point.payload, field: value}) for point in hybrid_points]
    with pytest.raises(LibraryQdrantError, match=f"private payload must not carry {field}"):
        validate_lms_payload_fields(bad_hybrid[0].payload, private=True)
    with pytest.raises(HybridQdrantError, match=f"private payload must not carry {field}"):
        hybrid_store.upsert_verified(collection_name=hybrid_collection, points=bad_hybrid)
    with pytest.raises(HybridQdrantError, match=f"private payload must not carry {field}"):
        LibraryHybridQdrantStore._validate_payload(bad_hybrid[0].payload, collection_name=hybrid_collection)
    # The unchanged private points are accepted: the refusal is the field, not the scope.
    hybrid_store.upsert_verified(collection_name=hybrid_collection, points=hybrid_points)
