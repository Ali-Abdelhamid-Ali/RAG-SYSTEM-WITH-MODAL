from __future__ import annotations

import json
from dataclasses import asdict
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from scr.DB.external_user import external_user_table
from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryNode, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.library.contracts import LibraryAccessDenied, LibraryActor, LibraryConflict, LibraryNotFound, ResourceDraft, SourceVersionDraft, VersionDraft
from scr.stores.library.core import LibraryRepository
from scr.stores.library.worker import LibraryWorker

# Every test in this module asserts a schema or constraint property of the
# library repository -- fencing, lease rows, owner-scoped idempotency keys,
# tombstones, reconciliation.  It used to build its schema with
# `create_engine("sqlite://")` and `Table.create`, which cannot show what
# MariaDB does: SQLite does not enforce foreign keys by default, ignores
# declared VARCHAR lengths, and never applies the Alembic migrations at all.
# The suite therefore accepted rows production rejects.  Everything here now
# runs on the guarded disposable MariaDB schema at the real migrated head.


@pytest.fixture
def library_session(migrated_native_schema):
    """A session on the guarded disposable MariaDB schema at the native head.

    `migrated_native_schema` has already upgraded the schema with Alembic and
    emptied the owned tables; it empties them again on teardown.  The two
    actor rows are the ERP-owned users this module's actors reference, and
    MariaDB -- unlike SQLite -- rejects a row without them.

    The session MUST be released before the outer fixture's cleanup runs:
    MariaDB holds row locks for an open transaction, and an abandoned session
    makes that cleanup wait out `innodb_lock_wait_timeout` and then fail.
    Depending on `migrated_native_schema` puts this teardown first.
    """

    session = Session(migrated_native_schema)
    session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student'), ('moderator')"))
    session.commit()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def test_source_staged_job_is_fenced_and_cannot_activate_before_verified_index(library_session) -> None:
    session = library_session
    student = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=student, draft=ResourceDraft("private", "course/a", None, "Anatomy", _digest("original"), "private"))
    version = repository.stage_source_version(actor=student, resource_id=resource.id, version_id=uuid4(), draft=SourceVersionDraft("private/x/y/file.txt", _digest("original"), "file.txt", "text/plain"))
    assert version.index_profile == "dense-v1"
    job = repository.accept_index_job(actor=student, resource_id=resource.id, version_id=version.id)
    claimed = repository.claim_next_job(lease_seconds=30)
    assert claimed is not None and claimed.id == job.id
    with pytest.raises(LibraryConflict):
        repository.activate_version(actor=student, resource_id=resource.id, version_id=version.id)
    extracted = "verified medical content"
    repository.record_extracted_text(job_id=job.id, lease_fence=claimed.lease_fence, draft=VersionDraft(extracted, _digest(extracted), '{"pages":1}'))
    repository.verify_claimed_index(job_id=job.id, lease_fence=claimed.lease_fence, indexed_text_digest=_digest(extracted))
    repository.complete_job(job_id=job.id, lease_fence=claimed.lease_fence, indexed_text_digest=_digest(extracted))
    session.commit()
    assert repository.get_active_version(actor=student, resource_id=resource.id).text_digest == _digest(extracted)


def test_hybrid_reindex_is_a_new_profiled_version_and_requires_matching_fenced_proof(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=actor, draft=ResourceDraft("private", "course/a", None, "Profiled", _digest("source"), "private"),
    )
    dense = repository.stage_source_version(
        actor=actor, resource_id=resource.id,
        draft=SourceVersionDraft("private/profile/dense.txt", _digest("source"), "dense.txt", "text/plain"),
    )
    dense_job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=dense.id)
    dense_claim = repository.claim_next_job(lease_seconds=30)
    assert dense_claim is not None and dense_claim.id == dense_job.id
    content = "immutable retained text"
    repository.record_extracted_text(job_id=dense_job.id, lease_fence=dense_claim.lease_fence, draft=VersionDraft(content, _digest(content), '{"chunks":[]}'))
    repository.verify_claimed_index(job_id=dense_job.id, lease_fence=dense_claim.lease_fence, indexed_text_digest=_digest(content))
    repository.complete_job(job_id=dense_job.id, lease_fence=dense_claim.lease_fence, indexed_text_digest=_digest(content))
    hybrid = repository.stage_reindex_version(
        actor=actor, resource_id=resource.id, source_version_id=dense.id, index_profile="hybrid-v1",
    )
    # ``accept_reindex_job`` (no caller) was removed on 2026-10-11; production
    # (``LibraryManagementService.retry_index``) queues the staged version with
    # ``accept_index_job``.
    reindex = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=hybrid.id)
    claim = repository.claim_next_job(lease_seconds=30)
    assert claim is not None and claim.id == reindex.id
    context = repository.get_claimed_index_context(job_id=reindex.id, lease_fence=claim.lease_fence)
    assert context.index_profile == "hybrid-v1"
    assert context.extraction_manifest == '{"chunks":[]}'
    with pytest.raises(LibraryConflict, match="profile"):
        repository.verify_claimed_index(job_id=reindex.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content))
    repository.verify_claimed_index(
        job_id=reindex.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content), index_profile="hybrid-v1",
    )
    with pytest.raises(LibraryConflict, match="profile"):
        repository.complete_job(job_id=reindex.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content))
    repository.complete_job(
        job_id=reindex.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content), index_profile="hybrid-v1",
    )
    # M13 T10: the superseded dense version is queued for cleanup at once.
    assert session.get(RagLibraryVersion, dense.id).state == "deletion_pending"
    assert session.get(RagLibraryVersion, hybrid.id).state == "active"


def test_reindex_rejects_unreviewed_index_profile(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=actor, draft=ResourceDraft("private", "course/a", None, "Profiled", _digest("source"), "private"),
    )
    version = repository.stage_source_version(
        actor=actor, resource_id=resource.id,
        draft=SourceVersionDraft("private/profile/source.txt", _digest("source"), "source.txt", "text/plain"),
    )
    version.extracted_text, version.text_digest = "retained", _digest("retained")
    with pytest.raises(LibraryConflict, match="index profile"):
        repository.stage_reindex_version(
            actor=actor, resource_id=resource.id, source_version_id=version.id, index_profile="browser-name",
        )


def test_live_search_lease_blocks_cleanup_until_expiry_or_release(library_session) -> None:
    session = library_session
    moderator = LibraryActor("moderator", frozenset({"moderator"}), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=moderator, draft=ResourceDraft("public", "course/a", None, "Public", _digest("original"), "academic_ephemeral"))
    version = repository.stage_source_version(actor=moderator, resource_id=resource.id, draft=SourceVersionDraft("academic/x/y/file.txt", _digest("original"), "file.txt", "text/plain"))
    job = repository.accept_index_job(actor=moderator, resource_id=resource.id, version_id=version.id)
    claimed = repository.claim_next_job(lease_seconds=30)
    assert claimed is not None
    repository.record_extracted_text(job_id=job.id, lease_fence=claimed.lease_fence, draft=VersionDraft("text", _digest("text")))
    repository.complete_job(job_id=job.id, lease_fence=claimed.lease_fence, indexed_text_digest=_digest("text"))
    repository.activate_version(actor=moderator, resource_id=resource.id, version_id=version.id)
    lease = repository.acquire_search_lease(actor=moderator, resource_id=resource.id, version_id=version.id, holder="search-1", seconds=720)
    with pytest.raises(LibraryConflict, match="search lease duration is invalid"):
        repository.acquire_search_lease(
            actor=moderator, resource_id=resource.id, version_id=version.id, holder="too-long", seconds=721,
        )
    repository.unpublish_resource(actor=moderator, resource_id=resource.id)
    cleanup = repository.request_version_cleanup(actor=moderator, resource_id=resource.id, version_id=version.id)
    assert cleanup.available_at > cleanup.created_at
    repository.release_search_lease(lease_id=lease.id, holder="search-1")
    # A later worker claim performs the final live-lease check before delete.
    assert cleanup.kind == "cleanup"


def test_capture_provenance_uses_live_leased_snapshot_after_unpublish(library_session) -> None:
    session = library_session
    actor = LibraryActor("moderator", frozenset({"moderator"}), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=actor, draft=ResourceDraft("public", "course/a", None, "Public", _digest("original"), "academic_ephemeral"))
    version = repository.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("academic/x/y/file.txt", _digest("original"), "file.txt", "text/plain"))
    job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
    claimed = repository.claim_next_job(lease_seconds=30)
    assert claimed is not None
    policy = {
        "min_tokens": 1, "max_tokens": 10, "distance_threshold": 0.5,
        "window_sentences": 1, "batch_size": 1, "max_units": 1,
        "max_characters": 100, "semantic": True, "timeout_seconds": 1.0,
    }
    chunking = {"algorithm": "sentence-window-semantic-v2", "policy": policy, "embedding_revision": "embedding", "tokenizer_revision": "tokenizer"}
    fingerprint = sha256(json.dumps(chunking, sort_keys=True).encode()).hexdigest()
    manifest = json.dumps({"format": "library-extraction-v2", "chunks": [{
        "index": 0, "text": "retained text", "chunking": chunking,
        "chunking_fingerprint": fingerprint, "token_count": 2, "boundary_reason": "document_end",
    }]})
    repository.record_extracted_text(job_id=job.id, lease_fence=claimed.lease_fence, draft=VersionDraft("retained text", _digest("retained text"), manifest))
    repository.complete_job(job_id=job.id, lease_fence=claimed.lease_fence, indexed_text_digest=_digest("retained text"))
    repository.activate_version(actor=actor, resource_id=resource.id, version_id=version.id)
    lease = repository.acquire_search_lease(actor=actor, resource_id=resource.id, version_id=version.id, holder="capture", seconds=720)
    repository.unpublish_resource(actor=actor, resource_id=resource.id)
    cleanup = repository.request_version_cleanup(actor=actor, resource_id=resource.id, version_id=version.id)
    assert cleanup.available_at > cleanup.created_at
    capture = repository.get_search_capture_chunk_provenance(
        lease_id=lease.id, holder="capture", resource_id=resource.id, version_id=version.id, chunk_indices=(0,),
    )
    assert capture is not None
    assert capture[0].text_sha256 == _digest("retained text")
    assert capture[0].chunk_policy_sha256 == fingerprint
    with pytest.raises(LibraryConflict, match="lease is not live"):
        repository.get_search_capture_chunk_provenance(
            lease_id=lease.id, holder="wrong", resource_id=resource.id, version_id=version.id, chunk_indices=(0,),
        )


def test_capture_provenance_declines_legacy_manifest_without_inventing_policy_hash(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=actor, draft=ResourceDraft("private", "course/a", None, "Notes", _digest("original"), "private"))
    version = repository.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("private/x/y/file.txt", _digest("original"), "file.txt", "text/plain"))
    job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
    claim = repository.claim_next_job(lease_seconds=30)
    assert claim is not None
    repository.record_extracted_text(job_id=job.id, lease_fence=claim.lease_fence, draft=VersionDraft(
        "legacy", _digest("legacy"), json.dumps({"format": "library-extraction-v2", "chunks": [{"index": 0, "text": "legacy"}]}),
    ))
    repository.verify_claimed_index(job_id=job.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest("legacy"))
    repository.complete_job(job_id=job.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest("legacy"))
    lease = repository.acquire_search_lease(actor=actor, resource_id=resource.id, version_id=version.id, holder="capture", seconds=30)
    assert repository.get_search_capture_chunk_provenance(
        lease_id=lease.id, holder="capture", resource_id=resource.id, version_id=version.id, chunk_indices=(0,),
    ) is None


def test_retrying_same_extraction_is_idempotent_and_a_stale_fence_cannot_complete(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=actor, draft=ResourceDraft("private", "course/a", None, "Notes", _digest("original"), "private"))
    version = repository.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("private/x/y/n.txt", _digest("original"), "n.txt", "text/plain"))
    job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id, max_attempts=2)
    first = repository.claim_next_job(lease_seconds=30)
    assert first is not None
    draft = VersionDraft("stable extraction", _digest("stable extraction"), "manifest")
    repository.record_extracted_text(job_id=job.id, lease_fence=first.lease_fence, draft=draft)
    assert repository.record_extracted_text(job_id=job.id, lease_fence=first.lease_fence, draft=draft).text_digest == draft.text_digest
    repository.fail_job(job_id=job.id, lease_fence=first.lease_fence, failure_code="index_unavailable", retryable=True)
    assert session.get(RagLibraryJob, job.id).available_at > utc_now()
    # Advance only this deterministic test clock boundary; production workers
    # observe the durable exponential delay.
    session.get(RagLibraryJob, job.id).available_at = utc_now()
    second = repository.claim_next_job(lease_seconds=30)
    assert second is not None and second.lease_fence > first.lease_fence
    with pytest.raises(LibraryConflict, match="lease is stale"):
        repository.complete_job(job_id=job.id, lease_fence=first.lease_fence, indexed_text_digest=draft.text_digest)
    repository.complete_job(job_id=job.id, lease_fence=second.lease_fence, indexed_text_digest=draft.text_digest)
    assert session.get(RagLibraryJob, job.id).failure_code is None


def test_failed_replacement_cannot_displace_an_existing_active_version(library_session) -> None:
    session = library_session
    moderator = LibraryActor("moderator", frozenset({"moderator"}), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=moderator, draft=ResourceDraft("public", "course/a", None, "Public", _digest("one"), "academic_ephemeral"))
    first = repository.stage_source_version(actor=moderator, resource_id=resource.id, draft=SourceVersionDraft("academic/x/1/a.txt", _digest("one"), "a.txt", "text/plain"))
    first_job = repository.accept_index_job(actor=moderator, resource_id=resource.id, version_id=first.id)
    first_claim = repository.claim_next_job(lease_seconds=30)
    assert first_claim is not None
    repository.record_extracted_text(job_id=first_job.id, lease_fence=first_claim.lease_fence, draft=VersionDraft("one", _digest("one")))
    repository.complete_job(job_id=first_job.id, lease_fence=first_claim.lease_fence, indexed_text_digest=_digest("one"))
    repository.activate_version(actor=moderator, resource_id=resource.id, version_id=first.id)
    second = repository.stage_source_version(actor=moderator, resource_id=resource.id, draft=SourceVersionDraft("academic/x/2/b.txt", _digest("two"), "b.txt", "text/plain"))
    second_job = repository.accept_index_job(actor=moderator, resource_id=resource.id, version_id=second.id)
    second_claim = repository.claim_next_job(lease_seconds=30)
    assert second_claim is not None
    repository.fail_job(job_id=second_job.id, lease_fence=second_claim.lease_fence, failure_code="extract_failed", retryable=False)
    assert repository.get_active_version(actor=moderator, resource_id=resource.id).id == first.id


def test_cleanup_fences_an_inflight_index_job_before_vector_cleanup(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=actor, draft=ResourceDraft("private", "course/a", None, "Notes", _digest("src"), "private"))
    version = repository.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("private/x/y/a.txt", _digest("src"), "a.txt", "text/plain"))
    index = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
    claimed = repository.claim_next_job(lease_seconds=30)
    assert claimed is not None
    original_lease_deadline = session.get(RagLibraryJob, index.id).lease_expires_at
    assert original_lease_deadline is not None
    cleanup = repository.request_version_cleanup(actor=actor, resource_id=resource.id, version_id=version.id)
    assert cleanup.kind == "cleanup"
    cancelled = session.get(RagLibraryJob, index.id)
    assert cancelled is not None and cancelled.state == "cancelled"
    assert cleanup.available_at >= original_lease_deadline + timedelta(seconds=30)
    with pytest.raises(LibraryConflict, match="lease is stale"):
        repository.record_extracted_text(job_id=index.id, lease_fence=claimed.lease_fence, draft=VersionDraft("late", _digest("late")))


def test_index_job_persists_only_valid_server_established_correlation(library_session) -> None:
    from scr.stores.library.contracts import LibraryCorrelation
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=actor, draft=ResourceDraft("private", "course/a", None, "Notes", _digest("src"), "private"))
    version = repository.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("private/x/y/a.txt", _digest("src"), "a.txt", "text/plain"))
    parent = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id, correlation=LibraryCorrelation("request-1", "a" * 32, parent))
    claimed = repository.claim_next_job(lease_seconds=30)
    assert claimed is not None and (job.request_id, claimed.trace_id, claimed.traceparent) == ("request-1", "a" * 32, parent)

@pytest.mark.non_rag_mariadb
def test_mariadb_fenced_claim_and_live_lease_cleanup_delay(migrated_native_schema) -> None:
    from sqlalchemy.orm import Session

    actor = LibraryActor("synthetic.reviewer@example.invalid", frozenset({"moderator"}), frozenset({"course/maria"}))
    with Session(migrated_native_schema) as session:
        repository = LibraryRepository(session)
        resource = repository.create_resource(actor=actor, draft=ResourceDraft("public", "course/maria", None, "Maria", _digest("maria-src"), "academic_ephemeral"))
        version = repository.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("academic/maria/v/doc.txt", _digest("maria-src"), "doc.txt", "text/plain"))
        job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
        claimed = repository.claim_next_job(lease_seconds=60)
        assert claimed is not None and claimed.id == job.id
        repository.record_extracted_text(job_id=job.id, lease_fence=claimed.lease_fence, draft=VersionDraft("maria text", _digest("maria text"), '{"chunks":[]}'))
        repository.complete_job(job_id=job.id, lease_fence=claimed.lease_fence, indexed_text_digest=_digest("maria text"))
        repository.activate_version(actor=actor, resource_id=resource.id, version_id=version.id)
        lease = repository.acquire_search_lease(actor=actor, resource_id=resource.id, version_id=version.id, holder="maria-search", seconds=720)
        with pytest.raises(LibraryConflict, match="search lease duration is invalid"):
            repository.acquire_search_lease(
                actor=actor, resource_id=resource.id, version_id=version.id, holder="maria-too-long", seconds=721,
            )
        repository.unpublish_resource(actor=actor, resource_id=resource.id)
        cleanup = repository.request_version_cleanup(actor=actor, resource_id=resource.id, version_id=version.id)
        assert cleanup.available_at > cleanup.created_at
        job_id = job.id
        stale_fence = claimed.lease_fence
        session.commit()
    with Session(migrated_native_schema) as verify:
        old_fence = LibraryRepository(verify)
        with pytest.raises(LibraryConflict, match="lease is stale"):
            old_fence.complete_job(job_id=job_id, lease_fence=stale_fence, indexed_text_digest=_digest("maria text"))


def test_resource_idempotency_is_owner_scope_bound_and_conflicts_on_changed_request(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    draft = ResourceDraft("private", "course/a", None, "Notes", _digest("src"), "private", "signed-key-1", _digest("request-1"))
    first = repository.create_resource(actor=actor, draft=draft)
    assert repository.create_resource(actor=actor, draft=draft).id == first.id
    with pytest.raises(LibraryConflict, match="idempotency"):
        repository.create_resource(actor=actor, draft=ResourceDraft("private", "course/a", None, "Changed", _digest("src"), "private", "signed-key-1", _digest("request-2")))


def test_replacement_idempotency_is_version_scoped_and_reserves_before_original_write(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=actor,
        draft=ResourceDraft("private", "course/a", None, "Notes", _digest("create-original"), "private", "create-key", _digest("create-request")),
    )
    first_id = uuid4()
    staged = repository.stage_source_version(
        actor=actor, resource_id=resource.id, version_id=first_id,
        idempotency_key="replace-key", request_digest=_digest("replacement-request"),
        draft=SourceVersionDraft("private/reserved/path.txt", _digest("replacement-original"), "path.txt", "text/plain"),
    )
    # The caller can now write exactly ``first_id``'s path.  A duplicate is
    # coalesced before any second path should be written.
    duplicate = repository.stage_source_version(
        actor=actor, resource_id=resource.id, version_id=uuid4(),
        idempotency_key="replace-key", request_digest=_digest("replacement-request"),
        draft=SourceVersionDraft("private/unused/path.txt", _digest("other-content"), "other.txt", "text/plain"),
    )
    assert duplicate.id == staged.id == first_id
    with pytest.raises(LibraryConflict, match="idempotency"):
        repository.stage_source_version(
            actor=actor, resource_id=resource.id, version_id=uuid4(),
            idempotency_key="replace-key", request_digest=_digest("different-request"),
            draft=SourceVersionDraft("private/other/path.txt", _digest("third-content"), "third.txt", "text/plain"),
        )


def test_private_resource_page_is_owner_course_scoped_keyset_metadata_without_fabricated_usage(library_session) -> None:
    session = library_session
    owner = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    first = repository.create_resource(actor=owner, draft=ResourceDraft("private", "course/a", None, "First", _digest("one"), "private"))
    second = repository.create_resource(actor=owner, draft=ResourceDraft("private", "course/a", None, "Second", _digest("two"), "private"))
    page = repository.list_private_resources_page(actor=owner, course_ref="course/a", limit=1)
    assert len(page.items) == 1 and page.next_cursor is not None
    assert page.items[0].token_count is None and page.items[0].original_size_bytes is None
    next_page = repository.list_private_resources_page(actor=owner, course_ref="course/a", cursor=page.next_cursor, limit=1)
    assert {page.items[0].resource_id, next_page.items[0].resource_id} == {first.id, second.id}
    denied_course = LibraryActor("student", frozenset(), frozenset())
    with pytest.raises(LibraryAccessDenied):
        repository.list_private_resources_page(actor=denied_course, course_ref="course/a", limit=10)


def test_private_resource_page_cannot_leak_another_allowed_course(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a", "course/b"}))
    repository = LibraryRepository(session)
    repository.create_resource(actor=actor, draft=ResourceDraft("private", "course/a", None, "A", _digest("a"), "private"))
    repository.create_resource(actor=actor, draft=ResourceDraft("private", "course/b", None, "B", _digest("b"), "private"))
    page = repository.list_private_resources_page(actor=actor, course_ref="course/a", limit=10)
    assert [item.title for item in page.items] == ["A"]


def test_resource_deletion_tombstones_the_resource_and_logs_its_audit_after_commit(library_session, monkeypatch) -> None:
    """``rag_library_audit`` was dropped in M8.2: each action is one
    ``library_audit`` safe event, emitted only once its transaction commits."""
    import scr.stores.library.audit_log as audit_log

    emitted: list[dict[str, object]] = []
    monkeypatch.setattr(audit_log, "log_metric", lambda event, **fields: emitted.append({"event": event, **fields}) or True)
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=actor, draft=ResourceDraft("private", "course/a", None, "Delete me", _digest("src"), "private"))
    version = repository.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("private/r/v/delete.txt", _digest("src"), "delete.txt", "text/plain"))
    cleanup = repository.request_resource_deletion(actor=actor, resource_id=resource.id)[0]
    cleanup.available_at = utc_now()
    claim = repository.claim_next_job(lease_seconds=30)
    assert claim is not None and claim.id == cleanup.id
    repository.complete_job(job_id=cleanup.id, lease_fence=claim.lease_fence)
    repository.finalize_resource_deletion(resource_id=resource.id)
    tombstone = session.get(RagLibraryResource, resource.id)
    assert tombstone is not None and tombstone.publication_state == "deleted"
    assert emitted == [], "logged before commit"
    session.commit()
    assert {event["event"] for event in emitted} == {"library_audit"}
    assert {event["audit_action"] for event in emitted} >= {
        "resource_created", "version_staged", "resource_deletion_requested",
    }
    assert all(event["audit_resource_id"] == str(resource.id) for event in emitted)
    assert not any("student" in str(event) for event in emitted), "the actor identity is never logged"
    with pytest.raises(LibraryNotFound):
        repository.get_resource_metadata(actor=actor, resource_id=resource.id)


def test_bounded_reconciliation_finishes_a_tombstone_after_finalizer_transaction_loss(library_session) -> None:
    """External cleanup plus job completion may survive a later finalizer outage."""
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=actor,
        draft=ResourceDraft("private", "course/a", None, "Recover deletion", _digest("src"), "private"),
    )
    version = repository.stage_source_version(
        actor=actor,
        resource_id=resource.id,
        draft=SourceVersionDraft("private/r/v/recover.txt", _digest("src"), "recover.txt", "text/plain"),
    )
    cleanup = repository.request_resource_deletion(actor=actor, resource_id=resource.id)[0]
    cleanup.available_at = utc_now()
    claim = repository.claim_next_job(lease_seconds=30)
    assert claim is not None and claim.id == cleanup.id
    # Model a lost finalizer transaction after idempotent external deletion and
    # successful fenced job completion.  The version is already a tombstone.
    repository.complete_job(job_id=cleanup.id, lease_fence=claim.lease_fence)
    session.commit()

    assert session.get(RagLibraryResource, resource.id).publication_state == "deletion_pending"
    assert repository.reconcile_pending_resource_deletions(limit=8) == 1
    assert session.get(RagLibraryResource, resource.id).publication_state == "deleted"
    assert repository.reconcile_pending_resource_deletions(limit=8) == 0


def test_reconciliation_never_deletes_a_resource_with_a_nonterminal_version(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=actor,
        draft=ResourceDraft("private", "course/a", None, "Still indexing", _digest("src"), "private"),
    )
    repository.stage_source_version(
        actor=actor,
        resource_id=resource.id,
        draft=SourceVersionDraft("private/r/v/pending.txt", _digest("src"), "pending.txt", "text/plain"),
    )
    resource.publication_state = "deletion_pending"

    assert repository.reconcile_pending_resource_deletions(limit=8) == 0
    assert session.get(RagLibraryResource, resource.id).publication_state == "deletion_pending"


def test_withdrawn_resource_rejects_new_versions_and_cannot_revive_cleanup(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=actor,
        draft=ResourceDraft("private", "course/a", None, "Withdrawn", _digest("src"), "private"),
    )
    version = repository.stage_source_version(
        actor=actor,
        resource_id=resource.id,
        draft=SourceVersionDraft("private/resource/v/original.txt", _digest("src"), "original.txt", "text/plain"),
    )
    repository.request_resource_deletion(actor=actor, resource_id=resource.id)

    with pytest.raises(LibraryConflict, match="being deleted"):
        repository.stage_source_version(
            actor=actor,
            resource_id=resource.id,
            draft=SourceVersionDraft("private/resource/v/replacement.txt", _digest("replacement"), "replacement.txt", "text/plain"),
        )
    with pytest.raises(LibraryConflict, match="being deleted"):
        repository.stage_reindex_version(actor=actor, resource_id=resource.id, source_version_id=version.id)


def test_shared_original_cleanup_has_one_deterministic_removal_owner(library_session) -> None:
    """Two cleanup workers may hold leases, but only one may unlink a shared path."""
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=actor,
        draft=ResourceDraft("private", "course/a", None, "Shared", _digest("src"), "private"),
    )
    path = "private/resource/shared/original.txt"
    first = repository.stage_source_version(
        actor=actor,
        resource_id=resource.id,
        draft=SourceVersionDraft(path, _digest("first"), "original.txt", "text/plain"),
    )
    second = repository.stage_source_version(
        actor=actor,
        resource_id=resource.id,
        draft=SourceVersionDraft(path, _digest("second"), "original.txt", "text/plain"),
    )
    cleanup_jobs = repository.request_resource_deletion(actor=actor, resource_id=resource.id)
    for cleanup in cleanup_jobs:
        cleanup.available_at = utc_now()

    claims = []
    while (claim := repository.claim_next_job(lease_seconds=30)) is not None:
        claims.append(claim)
    assert {claim.version_id for claim in claims} == {first.id, second.id}

    contexts = {
        claim.version_id: repository.get_claimed_cleanup_context(
            job_id=claim.id, lease_fence=claim.lease_fence,
        )
        for claim in claims
    }
    owners = [context for context in contexts.values() if context.original_relative_path == path]
    # The invariant that matters is that exactly one claim owns the physical
    # unlink and that every worker agrees on which -- never that it is a
    # particular one of the two.  `get_claimed_cleanup_context` designates it
    # with `ORDER BY RagLibraryVersion.id`, and on MariaDB that is NOT
    # Python's `min()` over the two UUIDs: MariaDB stores this column in its
    # native `uuid` type, whose sort order rearranges the UUID time fields
    # and so differs from big-endian byte order.  The previous SQLite fixture
    # stored the same column as `CHAR(32)`, where the two orders coincide, so
    # the assertion this replaces was an artifact of the fixture rather than
    # a property of the code.
    assert len(owners) == 1
    assert owners[0].version_id in {first.id, second.id}
    reread = {
        claim.version_id: repository.get_claimed_cleanup_context(
            job_id=claim.id, lease_fence=claim.lease_fence,
        ).original_relative_path
        for claim in claims
    }
    assert [version_id for version_id, value in reread.items() if value == path] == [owners[0].version_id]

    # Both contexts were read before either completion, reproducing concurrent
    # cleanup claims.  The designated owner alone receives the physical path.
    for claim in claims:
        repository.complete_job(job_id=claim.id, lease_fence=claim.lease_fence)
    assert {session.get(RagLibraryVersion, version_id).state for version_id in contexts} == {"deleted"}


def test_private_resource_page_derives_active_and_processing_from_verified_versions(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    active_resource = repository.create_resource(
        actor=actor,
        draft=ResourceDraft("private", "course/a", None, "Active notes", _digest("active-src"), "private"),
    )
    active_version = repository.stage_source_version(
        actor=actor,
        resource_id=active_resource.id,
        draft=SourceVersionDraft("private/active.txt", _digest("active-src"), "active.txt", "text/plain"),
    )
    active_job = repository.accept_index_job(actor=actor, resource_id=active_resource.id, version_id=active_version.id)
    active_claim = repository.claim_next_job(lease_seconds=30)
    assert active_claim is not None and active_claim.id == active_job.id
    active_text = "verified active text"
    repository.record_extracted_text(
        job_id=active_job.id, lease_fence=active_claim.lease_fence,
        draft=VersionDraft(active_text, _digest(active_text), '{"chunks":[]}'),
    )
    repository.verify_claimed_index(
        job_id=active_job.id, lease_fence=active_claim.lease_fence, indexed_text_digest=_digest(active_text),
    )
    repository.complete_job(
        job_id=active_job.id, lease_fence=active_claim.lease_fence, indexed_text_digest=_digest(active_text),
    )

    pending_resource = repository.create_resource(
        actor=actor,
        draft=ResourceDraft("private", "course/a", None, "Pending notes", _digest("pending-src"), "private"),
    )
    pending_version = repository.stage_source_version(
        actor=actor,
        resource_id=pending_resource.id,
        draft=SourceVersionDraft("private/pending.txt", _digest("pending-src"), "pending.txt", "text/plain"),
    )
    repository.accept_index_job(actor=actor, resource_id=pending_resource.id, version_id=pending_version.id)
    session.commit()

    page = repository.list_private_resources_page(actor=actor, course_ref="course/a", limit=10)
    items = {item.resource_id: item for item in page.items}

    assert items[active_resource.id].state == "active"
    assert items[active_resource.id].active_version_id == active_version.id
    assert items[pending_resource.id].state == "processing"
    assert items[pending_resource.id].active_version_id is None

    replacement = repository.stage_source_version(
        actor=actor, resource_id=active_resource.id,
        draft=SourceVersionDraft("private/replacement.txt", _digest("replacement"), "replacement.txt", "text/plain"),
    )
    replacement_job = repository.accept_index_job(actor=actor, resource_id=active_resource.id, version_id=replacement.id)
    claim = repository.claim_next_job(lease_seconds=30, allowed_job_ids=frozenset({replacement_job.id}))
    assert claim is not None
    repository.fail_job(job_id=claim.id, lease_fence=claim.lease_fence, failure_code="library_contract", retryable=False)
    items = {item.resource_id: item for item in repository.list_private_resources_page(actor=actor, course_ref="course/a").items}
    assert items[active_resource.id].state == "active"
    assert items[active_resource.id].active_version_id == active_version.id


def test_private_resource_page_reports_failed_staged_job_and_current_attempt_state(library_session) -> None:
    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=actor, draft=ResourceDraft("private", "course/a", None, "Failed notes", _digest("source"), "private"),
    )
    version = repository.stage_source_version(
        actor=actor, resource_id=resource.id,
        draft=SourceVersionDraft("private/failed.txt", _digest("source"), "failed.txt", "text/plain"),
    )
    repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
    claim = repository.claim_next_job(lease_seconds=30)
    assert claim is not None
    repository.fail_job(job_id=claim.id, lease_fence=claim.lease_fence, failure_code="library_contract", retryable=False)
    assert version.state == "staged"
    item = repository.list_private_resources_page(actor=actor, course_ref="course/a").items[0]
    assert item.state == "failed"
    assert item.active_version_id is None
    assert "failure_code" not in asdict(item)
    assert "library_contract" not in json.dumps(asdict(item), default=str)

    # A freshly staged version is the live way to try again: the explicit
    # ``retry_job`` port (no caller) was removed on 2026-10-11.  The page
    # reports the current attempt, whichever version it is on.
    replacement = repository.stage_source_version(
        actor=actor, resource_id=resource.id,
        draft=SourceVersionDraft("private/fresh.txt", _digest("source"), "fresh.txt", "text/plain"),
    )
    replacement_job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=replacement.id)
    assert repository.list_private_resources_page(actor=actor, course_ref="course/a").items[0].state == "processing"
    claim = repository.claim_next_job(lease_seconds=30, allowed_job_ids=frozenset({replacement_job.id}))
    assert claim is not None
    repository.fail_job(job_id=claim.id, lease_fence=claim.lease_fence, failure_code="library_contract", retryable=False)
    assert repository.list_private_resources_page(actor=actor, course_ref="course/a").items[0].state == "failed"
    second = repository.stage_source_version(
        actor=actor, resource_id=resource.id,
        draft=SourceVersionDraft("private/fresh-2.txt", _digest("source-2"), "fresh-2.txt", "text/plain"),
    )
    repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=second.id)
    assert repository.list_private_resources_page(actor=actor, course_ref="course/a").items[0].state == "processing"


def _assert_scoped_claim_isolates_pending_and_expired(session):
    actor = LibraryActor('student', frozenset(), frozenset({'course/a'}))
    repo = LibraryRepository(session)
    jobs = []
    for number in range(4):
        resource = repo.create_resource(actor=actor, draft=ResourceDraft('private', 'course/a', None, f'Scope {number}', _digest(str(number)), 'private'))
        version = repo.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft(f'private/{number}/source.txt', _digest(str(number)), 'source.txt', 'text/plain'))
        jobs.append(repo.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id))
    jobs[0].available_at = utc_now() - timedelta(days=1)
    jobs[1].state = 'processing'; jobs[1].lease_expires_at = utc_now() - timedelta(seconds=1)
    jobs[1].attempts = 1
    jobs[3].kind = 'cleanup'
    session.flush()
    assert repo.claim_next_job(lease_seconds=60, allowed_job_ids=frozenset()) is None
    claimed = repo.claim_next_job(lease_seconds=60, allowed_job_ids=frozenset({jobs[2].id}))
    assert claimed.id == jobs[2].id and claimed.lease_fence == 1
    assert jobs[0].state == 'pending' and jobs[0].attempts == 0
    assert jobs[1].state == 'processing' and jobs[1].attempts == 1
    assert repo.claim_next_job(lease_seconds=60, allowed_job_ids=frozenset({jobs[3].id})) is None
    assert jobs[3].state == 'pending'
    recovered = repo.claim_next_job(lease_seconds=60, allowed_job_ids=frozenset({jobs[1].id}))
    assert recovered.id == jobs[1].id and recovered.attempts == 2


def test_scoped_claim_filters_before_limit_and_does_not_recover_other_jobs(library_session):
    with library_session as session:
        _assert_scoped_claim_isolates_pending_and_expired(session)


@pytest.mark.parametrize('values', [['bad'], frozenset({'bad'}), frozenset(range(101))])
def test_scoped_claim_rejects_invalid_ids(library_session, values):
    with library_session as session:
        with pytest.raises(LibraryConflict, match='allowlist'):
            LibraryRepository(session).claim_next_job(lease_seconds=60, allowed_job_ids=values)


@pytest.mark.non_rag_mariadb
def test_scoped_claim_isolates_jobs_on_mariadb(migrated_native_schema):
    with Session(migrated_native_schema) as session, session.begin():
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student')"))
        _assert_scoped_claim_isolates_pending_and_expired(session)


def test_source_staging_rejects_unknown_index_profile_before_version_write(library_session):
    with library_session as session:
        actor=LibraryActor('student',frozenset(),frozenset({'course/a'}))
        repo=LibraryRepository(session)
        resource=repo.create_resource(actor=actor,draft=ResourceDraft('private','course/a',None,'Profile',_digest('p'),'private'))
        with pytest.raises(LibraryConflict,match='profile'):
            repo.stage_source_version(actor=actor,resource_id=resource.id,index_profile='other',draft=SourceVersionDraft('private/p/source.txt',_digest('p'),'source.txt','text/plain'))
        assert session.query(RagLibraryVersion).count()==0


def test_sqlite_accepted_a_resource_owner_mariadb_rejects(migrated_native_schema) -> None:
    """The fidelity gap this module's conversion closes, demonstrated directly.

    This test used to demonstrate the gap with `rag_library_resources.
    owner_user_id`, which was a foreign key onto the ERP-owned `tabUser.name`:
    SQLite accepted a private resource owned by a user that does not exist and
    MariaDB raised 1452.  That particular row is no longer rejected anywhere,
    because the database separation removed every foreign key from our tables
    into the university's schema -- our tables live in our own database and the
    identity is resolved through our API before the write, not by InnoDB
    against a schema we must not touch.  **The removal of that failure mode is
    an argument for the separation, not a loss of coverage**: the constraint
    was enforcing a reference into someone else's table, and three of its
    siblings were `RESTRICT`, which meant our rows could refuse the
    university's own `DELETE` of their own user.

    The gap itself is unchanged and still worth showing, so it is shown with a
    foreign key that survives -- one between two of *our* tables.  SQLite does
    not enforce foreign keys unless `PRAGMA foreign_keys=ON` is set per
    connection, and the previous `create_engine("sqlite://")` fixture never set
    it, so it stores a version pointing at a resource that does not exist.
    MariaDB rejects exactly that row.  Both halves run here so the gap is
    visible rather than asserted in prose.
    """

    from sqlalchemy import inspect
    from sqlalchemy.exc import IntegrityError

    orphan_resource_id = uuid4()

    def orphan_version() -> RagLibraryVersion:
        return RagLibraryVersion(
            id=uuid4(), resource_id=orphan_resource_id, version_number=1,
            original_retention="private", created_by_user_id="ghost.student@example.invalid",
        )

    # The schema the module used to build: ORM metadata on SQLite.
    sqlite_engine = create_engine("sqlite://")
    external_user_table.create(sqlite_engine)
    for model in (RagLibraryNode, RagLibraryResource, RagLibraryVersion, RagLibraryJob, RagLibrarySearchLease):
        model.__table__.create(sqlite_engine)
    with Session(sqlite_engine) as lenient:
        accepted = orphan_version()
        lenient.add(accepted)
        lenient.commit()
        assert accepted.id is not None, "SQLite stored a version whose resource does not exist"

    # The same row against the real migrated MariaDB head.
    with Session(migrated_native_schema) as strict:
        with pytest.raises(IntegrityError) as failure:
            strict.add(orphan_version())
            strict.flush()
        # 1452 is MariaDB's ER_NO_REFERENCED_ROW_2.
        assert "1452" in str(failure.value) or "foreign key" in str(failure.value).lower()
        strict.rollback()

    # And the separation itself, read from the live schema: `tabUser` is
    # present in this disposable fixture, and no owned table references it even
    # so.  A foreign key that reappears here has re-coupled us to the
    # university's database.
    with migrated_native_schema.connect() as connection:
        assert inspect(connection).has_table("tabUser")
        external = [
            (table, key["name"])
            for table in sorted(inspect(connection).get_table_names())
            if not table.startswith("tab")
            for key in inspect(connection).get_foreign_keys(table)
            if str(key.get("referred_table", "")).startswith("tab")
        ]
    assert external == [], f"owned tables still reference the ERP: {external}"


# The callback-era worker/vector integration is retired. These checks do
# not claim MariaDB coverage: every remaining SQL test requests the real
# harness and is marked by the shared collection hook.

def test_a_private_replacement_cleans_up_the_superseded_version_vectors_and_original_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_a_public_activation_cleans_up_the_version_it_supersedes_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_a_live_search_lease_defers_the_superseded_version_cleanup_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_a_reindex_cleans_up_the_old_vectors_but_keeps_the_shared_original_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_resource_deletion_after_a_replacement_reuses_the_queued_cleanup_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_resource_deletion_requeues_a_dead_automatic_cleanup_and_finishes_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_resource_deletion_keeps_a_live_cleanup_job_as_it_is_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_a_revived_cleanup_still_waits_for_a_live_search_lease_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_an_older_reindex_finishing_late_never_replaces_or_cleans_a_newer_upload_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_a_hybrid_replacement_cleans_the_superseded_hybrid_points_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()


def test_a_hybrid_cleanup_on_a_dense_only_worker_fails_and_resource_deletion_recovers_it_retired_refused():
    with pytest.raises(LibraryConflict, match="legacy_worker_retired"):
        LibraryWorker.__new__(LibraryWorker).run_once()
