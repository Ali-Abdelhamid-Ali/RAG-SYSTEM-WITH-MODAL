"""Qdrant payload version 2: the LMS placement and display titles (M13, T8).

``scr/stores/library/pipeline.py`` stamps ``lesson_ref``, ``component``,
``resource_title``, ``lesson_title`` and ``course_title`` on every new dense
and hybrid point; ``qdrant.py`` and ``hybrid_qdrant.py`` index ``lesson_ref``
and ``component`` on the university collections and validate the five fields
when present.  Version-1 points, which lack them, must stay readable.
"""
from __future__ import annotations

import warnings
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from qdrant_client.models import PayloadSchemaType

from scr.stores.library import hybrid_qdrant, qdrant
from scr.stores.library.contracts import ClaimedIndexContext
from scr.stores.library.hybrid_qdrant import (
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    LibraryHybridQdrantStore,
)
from scr.stores.library.pipeline import (
    LMS_PAYLOAD_FIELDS,
    PAYLOAD_VERSION,
    LibraryExtractedChunk,
    build_hybrid_vector_points,
    build_vector_points,
)
from scr.stores.library.qdrant import (
    STUDENT_COLLECTION,
    UNIVERSITY_COLLECTION,
    VECTOR_SIZE,
    LibraryQdrantStore,
)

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


def _dense_points(context: ClaimedIndexContext):
    return build_vector_points(context=context, chunks=_chunks(), vectors=[[0.25] * VECTOR_SIZE], extraction_manifest=MANIFEST)


def _hybrid_points(context: ClaimedIndexContext):
    embedding = SimpleNamespace(dense=(0.25,) * VECTOR_SIZE, sparse_indices=(3,), sparse_values=(0.5,))
    return build_hybrid_vector_points(context=context, chunks=_chunks(), embeddings=[embedding], extraction_manifest=MANIFEST)


def test_the_payload_version_moved_to_two_with_exactly_five_new_fields() -> None:
    assert PAYLOAD_VERSION == 2
    assert LMS_PAYLOAD_FIELDS == ("lesson_ref", "component", "resource_title", "lesson_title", "course_title")


def test_lesson_and_component_are_keyword_indexed_on_the_university_collections_only() -> None:
    for indexes, university, student in (
        (qdrant._COLLECTION_INDEXES, UNIVERSITY_COLLECTION, STUDENT_COLLECTION),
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


def _memory_stores():
    from qdrant_client import QdrantClient

    class _Dense(LibraryQdrantStore):
        # Local mode keeps no payload indexes (see test_hybrid_qdrant.py).
        def _validate_indexes(self, _name, _indexes):
            return None

    class _Hybrid(LibraryHybridQdrantStore):
        def _validate_indexes(self, _name, _indexes):
            return None

    dense, hybrid = _Dense(client=QdrantClient(":memory:")), _Hybrid(client=QdrantClient(":memory:"))
    with warnings.catch_warnings():
        # "Payload indexes have no effect in the local Qdrant" (once per process).
        warnings.simplefilter("ignore", UserWarning)
        dense.provision()
        hybrid.provision()
    return dense, hybrid


def _version_one(payload: dict[str, object]) -> dict[str, object]:
    old = {name: value for name, value in payload.items() if name not in LMS_PAYLOAD_FIELDS}
    old["payload_version"] = 1
    return old


@pytest.mark.parametrize('field',['text','source_name','owner_user_id','resource_title','lesson_title','course_title','lesson_ref','component'])
def test_retired_text_titles_and_native_owner_payloads_are_not_accepted(field):
    from dataclasses import replace

    from scr.stores.library.tuple_schema import RetrievalRefused
    from test.scr.stores.library.v2_support import SCHEMA, index, point, scope
    boundary,_=index()
    bad=replace(point(),payload={**point().payload,field:'TEST-CANARY'})
    with pytest.raises(RetrievalRefused,match='payload_schema_invalid'):
        boundary.upsert_readback(collection=SCHEMA.collection('academic'),scope=scope(),points=[bad])
