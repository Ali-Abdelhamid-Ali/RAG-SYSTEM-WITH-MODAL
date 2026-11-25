"""Application-management behavior for the access-checked RAG library."""

from __future__ import annotations

from hashlib import sha256
import json
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from scr.DB.models.rag_library import (
    RagLibraryNode,
    RagLibraryResource,
    RagLibraryVersion,
)
from scr.stores.library.contracts import (
    LibraryAccessDenied,
    LibraryActor,
    LibraryConflict,
    ResourceDraft,
    SourceVersionDraft,
    VersionDraft,
)
from scr.stores.library.core import LibraryRepository
from scr.stores.library.management import LibraryManagementService


COURSE = "course/hash"


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


# Every test here drives LibraryManagementService over the real repository and
# asserts persisted schema behaviour: publication state transitions, search
# lease scoping, retained extraction manifests, native selection resolution.
# It built its schema from ORM metadata on `create_engine("sqlite://")`, which
# applies no migration, enforces no foreign key and ignores declared column
# lengths, so it could not show what MariaDB does.  It now runs on the guarded
# disposable MariaDB schema at the real migrated head.
pytestmark = pytest.mark.non_rag_mariadb


@pytest.fixture
def session_factory(migrated_native_schema):
    """Short-transaction factory on the guarded disposable MariaDB schema.

    Every caller uses `factory.begin()`, so no transaction outlives its
    block; an abandoned one would hold MariaDB row locks and make the outer
    fixture's cleanup wait out `innodb_lock_wait_timeout`.
    """

    engine = migrated_native_schema
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        session.execute(
            text("INSERT IGNORE INTO tabUser (name) VALUES ('student'), ('moderator'), ('other')")
        )
        course = RagLibraryNode(
            source_system="catalog",
            source_id="anatomy-101",
            source_context="program:medicine",
            local_alias="course:anatomy-101",
            kind="course",
            title="Anatomy",
            course_ref=COURSE,
            study_level=2,
            semester_ref="term-1",
        )
        session.add(course)
    return factory


@pytest.fixture
def actors():
    return {
        "student": LibraryActor("student", frozenset(), frozenset({COURSE})),
        "other": LibraryActor("other", frozenset(), frozenset({COURSE})),
        "moderator": LibraryActor("moderator", frozenset({"moderator"}), frozenset({COURSE})),
    }


def _service(factory):
    return LibraryManagementService(factory)


def _active_public(factory, actor, *, chapter_ref: str | None = None, title: str = "Course guide",
                   original: str = "original"):
    with factory.begin() as session:
        repository = LibraryRepository(session)
        resource = repository.create_resource(
            actor=actor,
            draft=ResourceDraft("public", COURSE, chapter_ref, title, _digest(original), "academic_ephemeral"),
        )
        version = repository.stage_source_version(
            actor=actor,
            resource_id=resource.id,
            draft=SourceVersionDraft("academic/r/v/guide.txt", _digest(original), "guide.txt", "text/plain"),
        )
        job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
        claim = repository.claim_next_job(lease_seconds=30)
        assert claim is not None and claim.id == job.id
        repository.record_extracted_text(
            job_id=job.id,
            lease_fence=claim.lease_fence,
            draft=VersionDraft("verified course content", _digest("verified course content")),
        )
        repository.complete_job(
            job_id=job.id,
            lease_fence=claim.lease_fence,
            indexed_text_digest=_digest("verified course content"),
        )
        repository.activate_version(actor=actor, resource_id=resource.id, version_id=version.id)
        return resource.id, version.id


def _active_private_hybrid(factory, actor, *, content: str = "hybrid retained text"):
    with factory.begin() as session:
        repository = LibraryRepository(session)
        resource = repository.create_resource(
            actor=actor, draft=ResourceDraft("private", COURSE, None, "Hybrid notes", _digest("hybrid"), "private"),
        )
        version = repository.stage_source_version(
            actor=actor, resource_id=resource.id, index_profile="hybrid-v1",
            draft=SourceVersionDraft("private/r/v/hybrid.txt", _digest("hybrid"), "hybrid.txt", "text/plain"),
        )
        job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
        claim = repository.claim_next_job(lease_seconds=30)
        assert claim is not None and claim.id == job.id
        repository.record_extracted_text(job_id=job.id, lease_fence=claim.lease_fence, draft=VersionDraft(content, _digest(content)))
        repository.complete_job(
            job_id=job.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content), index_profile="hybrid-v1",
        )
        return resource.id, version.id


def test_retry_index_keeps_the_active_hybrid_profile(session_factory, actors):
    """M13 T10: a reindex never falls back to dense-v1 for a hybrid resource."""

    resource_id, version_id = _active_private_hybrid(session_factory, actors["student"])

    retry = _service(session_factory).retry_index(
        actor=actors["student"], resource_id=resource_id, version_id=version_id,
    )

    with session_factory.begin() as session:
        staged = session.get(RagLibraryVersion, retry.version_id)
        assert (staged.index_profile, staged.state) == ("hybrid-v1", "staged")
        assert session.get(RagLibraryVersion, version_id).state == "active"


def test_retry_index_without_an_active_version_is_refused_without_staging(session_factory, actors):
    resource_id, version_id = _active_private_hybrid(session_factory, actors["student"])
    with session_factory.begin() as session:
        resource = session.get(RagLibraryResource, resource_id)
        session.get(RagLibraryVersion, version_id).state = "ready"
        resource.active_version_id = None

    # B1 requires an active source; a ready version cannot regain visibility
    # through retry_index after its resource has been deactivated.
    with pytest.raises(LibraryConflict, match="reindex source is no longer active"):
        _service(session_factory).retry_index(
            actor=actors["student"], resource_id=resource_id, version_id=version_id,
        )

    with session_factory.begin() as session:
        versions = session.query(RagLibraryVersion).filter_by(resource_id=resource_id).all()
        assert [(version.id, version.state, version.index_profile) for version in versions] == [
            (version_id, "ready", "hybrid-v1"),
        ]
        assert session.get(RagLibraryResource, resource_id).active_version_id is None


def test_local_chapter_tree_rename_and_empty_delete_use_short_transactions(session_factory, actors):
    service = _service(session_factory)
    chapter = service.create_chapter(
        actor=actors["moderator"],
        course_ref=COURSE,
        parent_alias="course:anatomy-101",
        title="Week 1",
    )

    assert chapter.local_alias.startswith("chapter:")
    assert [node.local_alias for node in service.list_tree(actor=actors["student"], course_ref=COURSE)] == [
        "course:anatomy-101",
        chapter.local_alias,
    ]
    renamed = service.rename_node_display(actor=actors["moderator"], node_id=chapter.id, title="Week 1 notes")
    assert (renamed.title, renamed.display_title) == ("Week 1", "Week 1 notes")
    with session_factory() as session:
        imported = session.query(RagLibraryNode).filter_by(local_alias="course:anatomy-101").one()
        renamed_imported = service.rename_node_display(actor=actors["moderator"], node_id=imported.id, title="تشريح عملي")
    assert (renamed_imported.title, renamed_imported.display_title) == ("Anatomy", "تشريح عملي")
    service.delete_empty_local_chapter(actor=actors["moderator"], node_id=chapter.id)
    assert all(node.id != chapter.id for node in service.list_tree(actor=actors["student"], course_ref=COURSE))


def test_local_chapter_operations_reject_student_imported_and_referenced_nodes(session_factory, actors):
    service = _service(session_factory)
    with pytest.raises(LibraryAccessDenied):
        service.create_chapter(
            actor=actors["student"], course_ref=COURSE, parent_alias="course:anatomy-101", title="Not allowed"
        )

    with session_factory.begin() as session:
        course = session.query(RagLibraryNode).filter_by(local_alias="course:anatomy-101").one()
        local = RagLibraryNode(
            source_system="local", source_id=str(uuid4()), source_context=COURSE,
            local_alias="chapter:referenced", kind="chapter", title="Referenced",
            parent_id=course.id, course_ref=COURSE,
        )
        session.add(local)
        session.flush()
        session.add(
            RagLibraryResource(
                scope="private", owner_user_id="student", course_ref=COURSE,
                chapter_ref=local.local_alias, title="Private", publication_state="private", created_by_user_id="student",
            )
        )
        imported_id = course.id
        local_id = local.id
    renamed = service.rename_node_display(actor=actors["moderator"], node_id=imported_id, title="Renamed")
    assert renamed.display_title == "Renamed"
    with pytest.raises(LibraryConflict, match="not empty"):
        service.delete_empty_local_chapter(actor=actors["moderator"], node_id=local_id)


def test_management_lists_previews_unpublishes_retries_and_scopes_search_leases(session_factory, actors):
    resource_id, version_id = _active_public(session_factory, actors["moderator"])
    service = _service(session_factory)

    listed = service.list_resources(actor=actors["student"], course_ref=COURSE)
    assert [resource.id for resource in listed] == [resource_id]
    preview = service.version_preview(actor=actors["student"], resource_id=resource_id, version_id=version_id)
    assert preview.preview_text == "verified course content"
    candidates = service.acquire_search_candidates(
        actor=actors["student"],
        course_ref=COURSE,
        holder="request-1",
        chapter_refs=frozenset(),
        private_resource_ids=frozenset(),
    )
    assert candidates == []
    # A public course resource is intentionally searched only when the caller
    # explicitly selected its chapter.  This fixture has no chapter, so the
    # test creates one private selection below instead of widening public scope.
    with session_factory.begin() as session:
        repository = LibraryRepository(session)
        private = repository.create_resource(
            actor=actors["student"],
            draft=ResourceDraft("private", COURSE, None, "Selected notes", _digest("private"), "private"),
        )
        private_version = repository.stage_source_version(
            actor=actors["student"], resource_id=private.id,
            draft=SourceVersionDraft("private/r/v/notes.txt", _digest("private"), "notes.txt", "text/plain"),
        )
        private_job = repository.accept_index_job(actor=actors["student"], resource_id=private.id, version_id=private_version.id)
        claim = repository.claim_next_job(lease_seconds=30)
        assert claim is not None and claim.id == private_job.id
        repository.record_extracted_text(job_id=private_job.id, lease_fence=claim.lease_fence, draft=VersionDraft("private text", _digest("private text")))
        repository.verify_claimed_index(job_id=private_job.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest("private text"))
        repository.complete_job(job_id=private_job.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest("private text"))
    candidates = service.acquire_search_candidates(
        actor=actors["student"],
        course_ref=COURSE,
        holder="request-1",
        chapter_refs=frozenset(),
        private_resource_ids=frozenset({private.id}),
    )
    assert [(item.resource_id, item.version_id, item.index_profile) for item in candidates] == [
        (private.id, private_version.id, "hybrid-v1")
    ]
    service.release_search_candidate(lease_id=candidates[0].lease.id, holder="request-1")

    retry = service.retry_index(
        actor=actors["moderator"], resource_id=resource_id, version_id=version_id
    )
    assert retry.status == "pending"
    assert retry.version_id != version_id
    unpublished = service.unpublish_public_resource(actor=actors["moderator"], resource_id=resource_id)
    assert unpublished.publication_state == "draft"
    with pytest.raises(LibraryConflict, match="reindex source is no longer active"):
        service.retry_index(actor=actors["moderator"], resource_id=resource_id, version_id=version_id)
    with pytest.raises(LibraryAccessDenied):
        service.version_preview(actor=actors["other"], resource_id=resource_id, version_id=version_id)


def test_version_preview_exposes_only_bounded_legacy_manifest_chunks(session_factory, actors):
    resource_id, version_id = _active_public(session_factory, actors["moderator"])
    chunks = [
        {"index": index, "page": index, "text": "x"}
        for index in range(51)
    ]
    chunks[0]["token_count"] = 1
    manifest = json.dumps({
        "format": "library-extraction-v2",
        "chunks": chunks,
        "original_relative_path": "private/never-returned.pdf",
        "source_url": "https://never-returned.invalid/",
    })
    with session_factory.begin() as session:
        session.query(RagLibraryVersion).filter_by(id=version_id).one().extraction_manifest = manifest

    preview = _service(session_factory).version_preview(
        actor=actors["student"], resource_id=resource_id, version_id=version_id, limit=16_000,
    )

    assert len(preview.chunks) == 50
    assert sum(len(chunk.text) for chunk in preview.chunks) <= 16_000
    assert preview.truncated is True
    assert preview.chunks[0].page == 0 and preview.chunks[0].pages == (0,)
    assert preview.chunks[0].source_spans == () and preview.chunks[0].token_count == 1
    assert preview.chunking is None and preview.chunking_fingerprint is None


def test_version_preview_rejects_malformed_retained_manifest_after_authorization(session_factory, actors):
    resource_id, version_id = _active_public(session_factory, actors["moderator"])
    with session_factory.begin() as session:
        session.query(RagLibraryVersion).filter_by(id=version_id).one().extraction_manifest = (
            '{"format":"library-extraction-v2","chunks":[{"index":1,"page":0,"text":"bad"}]}'
        )

    with pytest.raises(LibraryConflict, match="preview chunk manifest"):
        _service(session_factory).version_preview(
            actor=actors["student"], resource_id=resource_id, version_id=version_id,
        )


def test_version_preview_preserves_v3_page_spans_without_returning_manifest_fields(session_factory, actors):
    resource_id, version_id = _active_public(session_factory, actors["moderator"])
    manifest = json.dumps({
        "format": "library-extraction-v3",
        "documents": [{"index": 0, "start": 0, "end": 23, "page": 7}],
        "chunks": [{
            "index": 0, "page": 7, "pages": [7], "text": "verified course content",
            "source_spans": [{"page": 7, "start": 0, "end": 23}],
        }],
        "source_url": "https://never-returned.invalid/",
    })
    with session_factory.begin() as session:
        session.query(RagLibraryVersion).filter_by(id=version_id).one().extraction_manifest = manifest

    preview = _service(session_factory).version_preview(
        actor=actors["student"], resource_id=resource_id, version_id=version_id,
    )

    assert preview.chunks[0].pages == (7,)
    assert preview.chunks[0].source_spans[0].start == 0
    assert preview.chunks[0].source_spans[0].end == 23


def test_authorized_preview_exposes_real_semantic_chunker_provenance(session_factory, actors, tmp_path):
    from langchain_core.documents import Document
    from scr.stores.documents.semantic_chunker import SemanticChunkPolicy, SemanticDocumentChunker
    from scr.stores.library.contracts import ClaimedIndexContext
    from scr.stores.library.pipeline import extract_staged_file
    from scr.stores.library.storage import LibraryOriginalStore

    resource_id, version_id = _active_public(session_factory, actors["moderator"])
    content = "One two. Three four."
    originals = LibraryOriginalStore(tmp_path)
    relative, digest = originals.write_private_original(
        resource_id=resource_id, version_id=version_id, filename="source.txt", content=content.encode(),
    )
    context = ClaimedIndexContext(
        job_id=uuid4(), lease_fence=1, resource_id=resource_id, version_id=version_id, scope="public",
        owner_user_id=None, course_ref=COURSE, chapter_ref=None, version_number=1,
        original_relative_path=relative, original_digest=digest, source_name="source.txt", source_media_type="text/plain",
        source_kind="file", source_url=None, extracted_text=None, text_digest=None, extraction_manifest=None,
    )
    document = Document(page_content=content, metadata={
        "source": "fixture", "resource_id": "resource", "version_id": "version", "owner_user_id": None,
        "course_ref": COURSE, "chapter_ref": None, "page": 0,
    })
    chunker = SemanticDocumentChunker(
        embed=lambda texts: [[1.0, 0.0] for _ in texts],
        token_count=lambda text: len(text.split()), embedding_revision="embed-r1", tokenizer_revision="tokenizer-r1",
        policy=SemanticChunkPolicy(min_tokens=1, max_tokens=10),
    )

    class Graph:
        def invoke(self, _state):
            return {"normalized_documents": [document], "chunks": chunker.split([document])}

    draft, _chunks = extract_staged_file(context=context, originals=originals, graph=Graph())
    with session_factory.begin() as session:
        version = session.query(RagLibraryVersion).filter_by(id=version_id).one()
        version.extracted_text, version.text_digest, version.extraction_manifest = (
            draft.extracted_text, draft.text_digest, draft.extraction_manifest,
        )

    preview = _service(session_factory).version_preview(
        actor=actors["student"], resource_id=resource_id, version_id=version_id,
    )
    assert preview.chunks[0].token_count == 4
    assert preview.chunks[0].boundary_reason == "whole_document"  # F9: a text within max_tokens is one chunk
    assert preview.chunking is not None and preview.chunking["algorithm"] == "langchain-experimental-semantic-v1"
    assert preview.chunking_fingerprint == chunker.fingerprint


def test_search_rejects_unavailable_selected_ids_instead_of_silently_falling_back(session_factory, actors):
    resource_id, _version_id = _active_public(session_factory, actors["moderator"])
    service = _service(session_factory)

    with pytest.raises(LibraryAccessDenied):
        service.acquire_search_candidates(
            actor=actors["student"],
            course_ref=COURSE,
            holder="request-foreign",
            chapter_refs=frozenset({"chapter:missing"}),
            private_resource_ids=frozenset(),
        )
    with pytest.raises(LibraryAccessDenied):
        service.acquire_search_candidates(
            actor=actors["other"],
            course_ref=COURSE,
            holder="request-private",
            chapter_refs=frozenset(),
            private_resource_ids=frozenset({resource_id}),
        )


def _local_chapter(factory, alias: str) -> None:
    with factory.begin() as session:
        course = session.query(RagLibraryNode).filter_by(local_alias="course:anatomy-101").one()
        session.add(RagLibraryNode(
            source_system="local", source_id=alias, source_context=COURSE, local_alias=alias, kind="chapter",
            title=alias, parent_id=course.id, course_ref=COURSE,
        ))


def _active_private(factory, actor, *, title: str):
    with factory.begin() as session:
        repository = LibraryRepository(session)
        resource = repository.create_resource(
            actor=actor, draft=ResourceDraft("private", COURSE, None, title, _digest(title), "private"),
        )
        version = repository.stage_source_version(
            actor=actor, resource_id=resource.id,
            draft=SourceVersionDraft("private/r/v/notes.txt", _digest(title), "notes.txt", "text/plain"),
        )
        job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
        claim = repository.claim_next_job(lease_seconds=30)
        assert claim is not None and claim.id == job.id
        repository.record_extracted_text(job_id=job.id, lease_fence=claim.lease_fence,
                                         draft=VersionDraft(f"{title} text", _digest(f"{title} text")))
        repository.verify_claimed_index(job_id=job.id, lease_fence=claim.lease_fence,
                                        indexed_text_digest=_digest(f"{title} text"))
        repository.complete_job(job_id=job.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(f"{title} text"))
        return resource.id, version.id


def test_search_leases_published_public_sources_of_the_selected_chapter_beside_the_selected_private_one(
        session_factory, actors):
    """The retrieval scope of an answer, pinned positively and negatively.

    A student who selects a chapter is searched over every *published* public
    resource of that chapter, and over their own selected private resource --
    nothing else: not a draft (unpublished) public resource of the same
    chapter, not a published one of an unselected chapter or of no chapter.
    This positive half was proved over HTTP by the ``POST /v1/nlp/search``
    journey step until that route (no caller) was removed on 2026-10-11; the
    answer path reaches the same method through ``retrieval_context``.
    """

    moderator, student = actors["moderator"], actors["student"]
    _local_chapter(session_factory, "chapter:week-1")
    _local_chapter(session_factory, "chapter:week-2")
    published, published_version = _active_public(
        session_factory, moderator, chapter_ref="chapter:week-1", title="Published guide", original="published")
    draft, _ = _active_public(session_factory, moderator, chapter_ref="chapter:week-1", title="Draft guide", original="draft")
    other_chapter, _ = _active_public(
        session_factory, moderator, chapter_ref="chapter:week-2", title="Week 2 guide", original="week-2")
    no_chapter, _ = _active_public(session_factory, moderator, title="Course-wide guide", original="course-wide")
    private, private_version = _active_private(session_factory, student, title="Selected notes")
    service = _service(session_factory)
    assert service.unpublish_public_resource(actor=moderator, resource_id=draft).publication_state == "draft"
    # Unpublishing also clears the active version, which the candidate loop
    # skips on its own.  Point the draft back at its indexed version so this
    # row is excluded only by the ``publication_state == "published"`` filter
    # (mutation-checked: dropping that filter fails this test).
    with session_factory.begin() as session:
        draft_row = session.get(RagLibraryResource, draft)
        draft_row.active_version_id = session.query(RagLibraryVersion.id).filter_by(resource_id=draft).scalar()
        assert draft_row.publication_state == "draft" and draft_row.active_version_id is not None

    candidates = service.acquire_search_candidates(
        actor=student, course_ref=COURSE, holder="request-scope",
        chapter_refs=frozenset({"chapter:week-1"}), private_resource_ids=frozenset({private}),
    )

    assert {(item.resource_id, item.version_id, item.scope, item.chapter_ref) for item in candidates} == {
        (published, published_version, "public", "chapter:week-1"),
        (private, private_version, "private", None),
    }
    assert not {draft, other_chapter, no_chapter} & {item.resource_id for item in candidates}
    assert all(item.lease.holder == "request-scope" for item in candidates)
    for item in candidates:
        service.release_search_candidate(lease_id=item.lease.id, holder="request-scope")

    # The chapter alone still yields the published public source; another
    # student cannot ride along on this student's private selection.
    public_only = service.acquire_search_candidates(
        actor=actors["other"], course_ref=COURSE, holder="request-other",
        chapter_refs=frozenset({"chapter:week-1"}), private_resource_ids=frozenset(),
    )
    assert [item.resource_id for item in public_only] == [published]
    service.release_search_candidate(lease_id=public_only[0].lease.id, holder="request-other")
    with pytest.raises(LibraryAccessDenied):
        service.acquire_search_candidates(
            actor=actors["other"], course_ref=COURSE, holder="request-foreign",
            chapter_refs=frozenset({"chapter:week-1"}), private_resource_ids=frozenset({private}),
        )


def test_native_raven_selection_resolves_only_current_actor_private_sources_and_course_chapters(session_factory, actors):
    """The bridge can snapshot identifiers only after server-side catalog checks."""

    canonical_course = "course/" + "a" * 64
    service = _service(session_factory)
    actor = LibraryActor("student", frozenset(), frozenset({canonical_course}))
    foreign = LibraryActor("other", frozenset(), frozenset({canonical_course}))
    with session_factory.begin() as session:
        course = RagLibraryNode(
            source_system="catalog", source_id="curriculum-row-2", source_context="program",
            local_alias="course:canonical", kind="course", title="Course",
            course_ref=canonical_course, study_level=2, semester_ref="term-1",
        )
        session.add(course)
        session.flush()
        chapter = RagLibraryNode(
            source_system="local", source_id="chapter-native", source_context=canonical_course,
            local_alias="chapter:native", kind="chapter", title="Week 1", parent_id=course.id,
            course_ref=canonical_course, study_level=2, semester_ref="term-1",
        )
        session.add(chapter)
        repository = LibraryRepository(session)
        resource = repository.create_resource(
            actor=actor,
            draft=ResourceDraft("private", canonical_course, None, "Notes", _digest("native"), "private"),
        )
        version = repository.stage_source_version(
            actor=actor, resource_id=resource.id,
            draft=SourceVersionDraft("private/r/v/notes.txt", _digest("native"), "notes.txt", "text/plain"),
        )
        job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
        claim = repository.claim_next_job(lease_seconds=30)
        assert claim is not None and claim.id == job.id
        repository.record_extracted_text(
            job_id=job.id, lease_fence=claim.lease_fence,
            draft=VersionDraft("native notes", _digest("native notes")),
        )
        repository.verify_claimed_index(job_id=job.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest("native notes"))
        repository.complete_job(job_id=job.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest("native notes"))

    selection = service.validate_native_raven_selection(
        actor=actor,
        course_ref=canonical_course,
        chapter_refs=["chapter:native"],
        private_resource_ids=[resource.id],
    )
    assert selection.chapter_refs == ("chapter:native",)
    assert selection.private_resource_ids == (str(resource.id),)

    with pytest.raises(LibraryAccessDenied):
        service.validate_native_raven_selection(
            actor=foreign,
            course_ref=canonical_course,
            chapter_refs=[],
            private_resource_ids=[resource.id],
        )
    with pytest.raises(LibraryAccessDenied):
        service.validate_native_raven_selection(
            actor=actor,
            course_ref=canonical_course,
            chapter_refs=["course:canonical"],
            private_resource_ids=[],
        )


# B1 (release 2026-11-08): the fixed 100-resource cap refused every question
# on a large LMS course.  A selection is now bounded by
# ``RAVEN_LIBRARY_SEARCH_MAX_RESOURCES`` and leased in one bulk transaction.

def _bulk_public_resources(factory, *, count: int, chapter_ref: str) -> dict:
    """``count`` published public resources with an active version, inserted directly."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    expected = {}
    with factory.begin() as session:
        resources, versions = [], []
        for index in range(count):
            resource_id, version_id = uuid4(), uuid4()
            resources.append(RagLibraryResource(
                id=resource_id, scope="public", course_ref=COURSE, chapter_ref=chapter_ref,
                title=f"Book {index}", publication_state="published", active_version_id=version_id,
                created_by_user_id="moderator", created_at=now - timedelta(seconds=index), updated_at=now,
            ))
            versions.append(RagLibraryVersion(
                id=version_id, resource_id=resource_id, version_number=1, state="active",
                index_profile="hybrid-v1", original_retention="academic_ephemeral",
                created_by_user_id="moderator", created_at=now,
            ))
            expected[resource_id] = version_id
        session.add_all(resources)
        session.flush()
        session.add_all(versions)
    return expected


@pytest.mark.parametrize("count", [150, 1200])
def test_a_large_course_selection_is_leased_in_one_bulk_transaction(session_factory, actors, count):
    from time import perf_counter
    from scr.DB.models.rag_library import RagLibrarySearchLease

    _local_chapter(session_factory, "chapter:large")
    expected = _bulk_public_resources(session_factory, count=count, chapter_ref="chapter:large")
    from scr.stores.library.management import LibraryManagementSettings
    # 1,200 is above the code default (1,000): the setting is what admits it.
    service = LibraryManagementService(session_factory, LibraryManagementSettings(search_max_resources=2_000))
    started = perf_counter()
    candidates = service.acquire_search_candidates(
        actor=actors["student"], course_ref=COURSE, holder=f"request-{count}",
        chapter_refs=frozenset({"chapter:large"}), private_resource_ids=frozenset(),
    )
    elapsed = perf_counter() - started
    assert {item.resource_id: item.version_id for item in candidates} == expected
    assert {item.index_profile for item in candidates} == {"hybrid-v1"}
    assert {item.chapter_title for item in candidates} == {"chapter:large"}
    assert all(item.lease.holder == f"request-{count}" for item in candidates)
    assert elapsed < 1.0, f"candidate filtering took {elapsed:.3f}s"
    assert service.has_search_candidates(
        actor=actors["student"], course_ref=COURSE, chapter_refs=frozenset({"chapter:large"}),
        private_resource_ids=frozenset(),
    ) is True
    with session_factory() as session:
        assert session.query(RagLibrarySearchLease).filter_by(holder=f"request-{count}").count() == count
    assert service.release_search_candidates(holder=f"request-{count}") == count
    with session_factory() as session:
        assert session.query(RagLibrarySearchLease).filter_by(holder=f"request-{count}").count() == 0


def test_a_selection_over_the_setting_is_refused_with_its_code(session_factory, actors):
    from scr.stores.library.management import LibraryManagementSettings

    _local_chapter(session_factory, "chapter:capped")
    _bulk_public_resources(session_factory, count=12, chapter_ref="chapter:capped")
    service = LibraryManagementService(session_factory, LibraryManagementSettings(search_max_resources=11))
    with pytest.raises(LibraryConflict, match="too large") as refused:
        service.acquire_search_candidates(
            actor=actors["student"], course_ref=COURSE, holder="request-capped",
            chapter_refs=frozenset({"chapter:capped"}), private_resource_ids=frozenset(),
        )
    assert refused.value.code == "search_selection_too_large"
    assert LibraryManagementService(
        session_factory, LibraryManagementSettings(search_max_resources=12),
    ).acquire_search_candidates(
        actor=actors["student"], course_ref=COURSE, holder="request-fits",
        chapter_refs=frozenset({"chapter:capped"}), private_resource_ids=frozenset(),
    )


def test_a_bulk_lease_refuses_a_version_that_stopped_being_active(session_factory, actors):
    _local_chapter(session_factory, "chapter:stale")
    expected = _bulk_public_resources(session_factory, count=3, chapter_ref="chapter:stale")
    stale_resource = next(iter(expected))
    with session_factory.begin() as session:
        session.get(RagLibraryVersion, expected[stale_resource]).state = "superseded"
        repository = LibraryRepository(session)
        with pytest.raises(LibraryConflict) as refused:
            repository.acquire_search_leases(actor=actors["student"], pairs=list(expected.items()),
                                             holder="request-stale", seconds=60)
        assert refused.value.code == "search_inactive_version"


def test_an_acquisition_deletes_expired_leases_only_when_one_exists(session_factory, actors):
    """2026-11-11: the range delete ran on every acquisition and deadlocked under load."""
    from datetime import timedelta
    from uuid import uuid4

    from sqlalchemy import event
    from scr.DB.models.rag_library import RagLibrarySearchLease

    _local_chapter(session_factory, "chapter:expiry")
    expected = _bulk_public_resources(session_factory, count=3, chapter_ref="chapter:expiry")
    service = LibraryManagementService(session_factory)
    deletes: list[str] = []

    def count_deletes(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("DELETE") and "rag_library_search_leases" in statement:
            deletes.append(statement)

    with session_factory() as session:
        engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", count_deletes)
    try:
        service.acquire_search_candidates(
            actor=actors["student"], course_ref=COURSE, holder="request-clean",
            chapter_refs=frozenset({"chapter:expiry"}), private_resource_ids=frozenset(),
        )
        assert deletes == []          # nothing expired: no locking delete at all
        resource_id, version_id = next(iter(expected.items()))
        from datetime import datetime, timezone
        with session_factory.begin() as session:
            session.add(RagLibrarySearchLease(id=uuid4(), resource_id=resource_id, version_id=version_id,
                                              holder="crashed-request",
                                              expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)))
        service.acquire_search_candidates(
            actor=actors["student"], course_ref=COURSE, holder="request-after-crash",
            chapter_refs=frozenset({"chapter:expiry"}), private_resource_ids=frozenset(),
        )
        assert len(deletes) == 1      # the expired lease is still cleaned up
        with session_factory() as session:
            assert session.query(RagLibrarySearchLease).filter_by(holder="crashed-request").count() == 0
    finally:
        event.remove(engine, "before_cursor_execute", count_deletes)
