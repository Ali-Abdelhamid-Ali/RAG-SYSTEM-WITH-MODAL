from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4
import warnings

import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchValue
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from scr.DB.external_user import external_user_table
from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryNode, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.library.contracts import LibraryAccessDenied, LibraryActor, LibraryConflict, LibraryNotFound, ResourceDraft, SourceVersionDraft, VersionDraft
from scr.stores.library.core import LibraryRepository, run_retried_transaction
from scr.stores.library.hybrid_qdrant import (
    HYBRID_INDEX_PROFILE, HYBRID_MODEL, HYBRID_MODEL_REVISION, HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION, HybridLibraryVectorPoint, LibraryHybridQdrantStore,
)
from scr.stores.library.pipeline import LibraryExtractedChunk, LibraryIndexPipeline
from scr.stores.library.qdrant import VECTOR_SIZE
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.library.worker import LibraryWorker


# Every test in this module asserts a schema or constraint property of the
# library repository -- fencing, lease rows, owner-scoped idempotency keys,
# tombstones, reconciliation.  It used to build its schema with
# `create_engine("sqlite://")` and `Table.create`, which cannot show what
# MariaDB does: SQLite does not enforce foreign keys by default, ignores
# declared VARCHAR lengths, and never applies the Alembic migrations at all.
# The suite therefore accepted rows production rejects.  Everything here now
# runs on the guarded disposable MariaDB schema at the real migrated head.
pytestmark = pytest.mark.non_rag_mariadb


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
    assert version.index_profile == "hybrid-v1"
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
    # A worker that claims the retired dense-v1 profile is refused (D1);
    # omitting it means the one writable profile, hybrid-v1.
    with pytest.raises(LibraryConflict, match="profile"):
        repository.verify_claimed_index(
            job_id=reindex.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content), index_profile="dense-v1",
        )
    repository.verify_claimed_index(
        job_id=reindex.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content), index_profile="hybrid-v1",
    )
    with pytest.raises(LibraryConflict, match="profile"):
        repository.complete_job(
            job_id=reindex.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content), index_profile="dense-v1",
        )
    repository.complete_job(
        job_id=reindex.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content), index_profile="hybrid-v1",
    )
    # M13 T10: the superseded version is queued for cleanup at once.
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


def test_a_writer_is_checked_for_ownership_before_the_deletion_state(library_session) -> None:
    """Plan 1.2 (2026-11-10): another student learns nothing of a file's deletion state."""
    session = library_session
    owner = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    other = LibraryActor("moderator", frozenset(), frozenset({"course/a"}))  # an ordinary student here
    repository = LibraryRepository(session)
    resource = repository.create_resource(
        actor=owner,
        draft=ResourceDraft("private", "course/a", None, "Mine", _digest("mine"), "private"),
    )
    repository.stage_source_version(
        actor=owner,
        resource_id=resource.id,
        draft=SourceVersionDraft("private/resource/v/original.txt", _digest("mine"), "original.txt", "text/plain"),
    )
    repository.request_resource_deletion(actor=owner, resource_id=resource.id)

    with pytest.raises(LibraryConflict) as pending:
        repository.request_resource_deletion(actor=owner, resource_id=resource.id)
    assert pending.value.code == "resource_being_deleted"
    with pytest.raises(LibraryAccessDenied):
        repository.request_resource_deletion(actor=other, resource_id=resource.id)

    resource.publication_state = "deleted"  # the worker's tombstone (finalize_resource_deletion)
    session.flush()
    with pytest.raises(LibraryConflict) as deleted:
        repository.request_resource_deletion(actor=owner, resource_id=resource.id)
    assert deleted.value.code == "resource_deleted"
    with pytest.raises(LibraryAccessDenied):
        repository.request_resource_deletion(actor=other, resource_id=resource.id)


def test_a_staging_key_reused_with_another_request_has_its_own_code(library_session) -> None:
    """Plan 1.4 (2026-11-10): the mobile API answers this conflict with its own message."""
    repository = LibraryRepository(library_session)
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    first = ResourceDraft("private", "course/a", None, "Notes", _digest("a"), "private", "reused-key", _digest("one"))
    assert repository.create_resource(actor=actor, draft=first).id == repository.create_resource(actor=actor, draft=first).id
    with pytest.raises(LibraryConflict, match="different request") as reused:
        repository.create_resource(actor=actor, draft=ResourceDraft(
            "private", "course/a", None, "Notes", _digest("b"), "private", "reused-key", _digest("two")))
    assert reused.value.code == "idempotency_key_reused"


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


# --- M13 T10: a superseded version is cleaned up automatically ------------
#
# These drive the real repository on MariaDB, the real ``LibraryWorker`` for
# the cleanup job, a real ``LibraryOriginalStore`` on ``tmp_path`` and the
# real hybrid Qdrant store over a local in-memory ``QdrantClient``; only the
# embedder is a deterministic text hash (no paid call, no network).


class _MemoryHybridStore(LibraryHybridQdrantStore):
    # Same local-mode allowance as ``test_hybrid_qdrant.py``.
    def _validate_indexes(self, *_args) -> None:
        return None


class _HashEmbedder:
    def embed_texts(self, texts, *, timeout_seconds=660):
        embeddings = []
        for value in texts:
            raw = [(byte / 255.0) - 0.5 for byte in sha256(value.encode("utf-8")).digest() * 32][:VECTOR_SIZE]
            norm = sum(item * item for item in raw) ** 0.5
            embeddings.append(SimpleNamespace(
                dense=tuple(item / norm for item in raw), sparse_indices=(1,), sparse_values=(0.5,),
            ))
        return embeddings

    def validate_configuration(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture
def cleanup_env(migrated_native_schema, tmp_path, monkeypatch):
    # qdrant-client shows its local-mode payload-index warning once per
    # process (``SEEN_MESSAGES``).  Isolate that set so these tests do not
    # consume the warning ``test_hybrid_qdrant.py`` asserts later in the run.
    from qdrant_client.common import client_warnings

    monkeypatch.setattr(client_warnings, "SEEN_MESSAGES", set())
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with factory.begin() as session:
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student'), ('moderator')"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # local mode: "Payload indexes have no effect"
        client = QdrantClient(":memory:")
        hybrid = _MemoryHybridStore(client=client)
        hybrid.provision()
    originals = LibraryOriginalStore(tmp_path)
    worker = LibraryWorker(
        session_factory=factory, pipeline=SimpleNamespace(), originals=originals, hybrid_qdrant=hybrid, lease_seconds=60,
    )
    env = SimpleNamespace(
        factory=factory, client=client, originals=originals, root=tmp_path,
        writer=LibraryIndexPipeline(originals=SimpleNamespace(), hybrid_qdrant=hybrid, hybrid_embedder=_HashEmbedder()),
        worker=worker, hybrid=hybrid, hybrid_worker=worker,
        student=LibraryActor("student", frozenset(), frozenset({"course/a"})),
        moderator=LibraryActor("moderator", frozenset({"moderator"}), frozenset({"course/a"})),
    )
    try:
        yield env
    finally:
        client.close()


def _points(env, collection: str, version_id) -> int:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return env.client.count(
            collection_name=collection,
            count_filter=Filter(must=[FieldCondition(key="version_id", match=MatchValue(value=str(version_id)))]),
            exact=True,
        ).count


def _run_claimed_index(env, *, job_id, content: str) -> None:
    """Claim one index job and finish it the way the worker does, with real vectors."""

    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        claim = repository.claim_next_job(lease_seconds=60, allowed_job_ids=frozenset({job_id}))
        assert claim is not None and claim.id == job_id
        context = repository.get_claimed_index_context(job_id=claim.id, lease_fence=claim.lease_fence)
    words = content.split()
    chunks = [LibraryExtractedChunk(index=index, text=" ".join(words[index * 3:index * 3 + 3]), page=1) for index in range((len(words) + 2) // 3)]
    manifest = json.dumps({"format": "library-extraction-v2", "chunks": [
        {"index": chunk.index, "page": 1, "text": chunk.text} for chunk in chunks
    ]})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        env.writer.index(context=context, chunks=chunks, extraction_manifest=manifest)
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        if context.extracted_text is None:
            repository.record_extracted_text(
                job_id=claim.id, lease_fence=claim.lease_fence, draft=VersionDraft(content, _digest(content), manifest),
            )
        digest = context.text_digest or _digest(content)
        repository.verify_claimed_index(job_id=claim.id, lease_fence=claim.lease_fence, indexed_text_digest=digest)
        repository.complete_job(job_id=claim.id, lease_fence=claim.lease_fence, indexed_text_digest=digest)


def _upload_version(env, *, actor, resource_id, scope: str, content: str):
    version_id = uuid4()
    write = env.originals.write_private_original if scope == "private" else env.originals.write_academic_original
    relative, digest = write(resource_id=resource_id, version_id=version_id, filename="notes.txt", content=content.encode())
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        version = repository.stage_source_version(
            actor=actor, resource_id=resource_id, version_id=version_id,
            draft=SourceVersionDraft(relative, digest, "notes.txt", "text/plain"),
        )
        job = repository.accept_index_job(actor=actor, resource_id=resource_id, version_id=version.id)
        job_id = job.id
    _run_claimed_index(env, job_id=job_id, content=content)
    return version_id, relative


def _private_resource(env):
    with env.factory.begin() as session:
        resource = LibraryRepository(session).create_resource(
            actor=env.student, draft=ResourceDraft("private", "course/a", None, "Notes", _digest("notes"), "private"),
        )
        return resource.id


def _cleanup_job(env, version_id):
    with env.factory.begin() as session:
        return session.scalars(select(RagLibraryJob).where(
            RagLibraryJob.version_id == version_id, RagLibraryJob.kind == "cleanup",
        )).one_or_none()


def test_a_private_replacement_cleans_up_the_superseded_version_vectors_and_original(cleanup_env) -> None:
    env = cleanup_env
    resource_id = _private_resource(env)
    old_id, old_path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="optic nerve carries visual signals to the brain")
    assert _cleanup_job(env, old_id) is None
    new_id, new_path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="retina photoreceptors rods and cones adapt")

    # The fenced completion that switched the active version queued the
    # superseded version's cleanup in the same transaction.
    job = _cleanup_job(env, old_id)
    assert job is not None and job.state == "pending"
    with env.factory.begin() as session:
        assert session.get(RagLibraryVersion, old_id).state == "deletion_pending"
        assert session.get(RagLibraryResource, resource_id).active_version_id == new_id
    assert _points(env, HYBRID_STUDENT_COLLECTION, old_id) > 0

    result = env.worker.run_once()

    assert (result.outcome, result.kind, result.job_id) == ("completed", "cleanup", str(job.id))
    assert _points(env, HYBRID_STUDENT_COLLECTION, old_id) == 0
    assert _points(env, HYBRID_STUDENT_COLLECTION, new_id) > 0
    assert not (env.root / old_path).exists()
    assert (env.root / new_path).exists()
    with env.factory.begin() as session:
        old = session.get(RagLibraryVersion, old_id)
        assert (old.state, old.extracted_text, old.original_relative_path) == ("deleted", None, None)
        resource = session.get(RagLibraryResource, resource_id)
        assert (resource.active_version_id, resource.publication_state) == (new_id, "private")
        assert session.get(RagLibraryVersion, new_id).state == "active"


def test_a_public_activation_cleans_up_the_version_it_supersedes(cleanup_env) -> None:
    env = cleanup_env
    with env.factory.begin() as session:
        resource_id = LibraryRepository(session).create_resource(
            actor=env.moderator, draft=ResourceDraft("public", "course/a", None, "Guide", _digest("guide"), "academic_ephemeral"),
        ).id
    old_id, old_path = _upload_version(env, actor=env.moderator, resource_id=resource_id, scope="public", content="glaucoma raises intraocular pressure over time")
    with env.factory.begin() as session:
        LibraryRepository(session).activate_version(actor=env.moderator, resource_id=resource_id, version_id=old_id)
    assert _cleanup_job(env, old_id) is None
    new_id, _ = _upload_version(env, actor=env.moderator, resource_id=resource_id, scope="public", content="cornea refracts incoming light onto the lens")
    # A public version is ready, not active, until a moderator approves it.
    assert _cleanup_job(env, old_id) is None
    with env.factory.begin() as session:
        LibraryRepository(session).activate_version(actor=env.moderator, resource_id=resource_id, version_id=new_id)

    job = _cleanup_job(env, old_id)
    assert job is not None and job.state == "pending"
    assert _points(env, HYBRID_UNIVERSITY_COLLECTION, old_id) > 0

    result = env.worker.run_once()

    assert (result.outcome, result.kind) == ("completed", "cleanup")
    assert _points(env, HYBRID_UNIVERSITY_COLLECTION, old_id) == 0
    assert _points(env, HYBRID_UNIVERSITY_COLLECTION, new_id) > 0
    assert not (env.root / old_path).exists()
    with env.factory.begin() as session:
        assert session.get(RagLibraryVersion, old_id).state == "deleted"
        resource = session.get(RagLibraryResource, resource_id)
        assert (resource.active_version_id, resource.publication_state) == (new_id, "published")


def test_the_same_bytes_restaged_become_a_new_version_that_waits_for_approval(cleanup_env) -> None:
    """Plan 2026-11-19 (4.3): ``lms_content restage`` uploads identical bytes to re-chunk them.

    The same digest is not deduplicated into the old version: a new version is
    staged and indexed, the old one keeps answering, and only approval swaps them.
    """
    env = cleanup_env
    with env.factory.begin() as session:
        resource_id = LibraryRepository(session).create_resource(
            actor=env.moderator, draft=ResourceDraft("public", "course/a", None, "Lecture", _digest("lecture"), "academic_ephemeral"),
        ).id
    content = "the retina has ten layers and three important ones"
    old_id, _ = _upload_version(env, actor=env.moderator, resource_id=resource_id, scope="public", content=content)
    with env.factory.begin() as session:
        LibraryRepository(session).activate_version(actor=env.moderator, resource_id=resource_id, version_id=old_id)
    new_id, _ = _upload_version(env, actor=env.moderator, resource_id=resource_id, scope="public", content=content)
    assert new_id != old_id
    with env.factory.begin() as session:
        resource = session.get(RagLibraryResource, resource_id)
        assert resource.active_version_id == old_id
        assert (session.get(RagLibraryVersion, new_id).state, session.get(RagLibraryVersion, old_id).state) == ("ready", "active")
        LibraryRepository(session).activate_version(actor=env.moderator, resource_id=resource_id, version_id=new_id)
    with env.factory.begin() as session:
        assert session.get(RagLibraryResource, resource_id).active_version_id == new_id
        assert session.get(RagLibraryVersion, old_id).state in {"superseded", "deletion_pending"}


def test_a_live_search_lease_defers_the_superseded_version_cleanup(cleanup_env) -> None:
    env = cleanup_env
    resource_id = _private_resource(env)
    old_id, old_path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="lens accommodation for near vision tasks")
    with env.factory.begin() as session:
        LibraryRepository(session).acquire_search_lease(
            actor=env.student, resource_id=resource_id, version_id=old_id, holder="search-1", seconds=600,
        )
    new_id, _ = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="macula central high acuity vision region")

    job = _cleanup_job(env, old_id)
    assert job is not None
    with env.factory.begin() as session:
        lease_until = session.scalars(select(RagLibrarySearchLease.expires_at).where(RagLibrarySearchLease.version_id == old_id)).one()
    assert job.available_at >= lease_until > utc_now()

    # The search that still reads the superseded version keeps its vectors.
    assert env.worker.run_once().outcome == "idle"
    assert _points(env, HYBRID_STUDENT_COLLECTION, old_id) > 0
    assert (env.root / old_path).exists()
    with env.factory.begin() as session:
        assert session.get(RagLibraryVersion, old_id).state == "deletion_pending"
        assert session.get(RagLibraryJob, job.id).state == "pending"

    # Once the lease has expired the deferred job runs.
    with env.factory.begin() as session:
        past = utc_now() - timedelta(seconds=1)
        session.get(RagLibrarySearchLease, session.scalars(select(RagLibrarySearchLease.id).where(RagLibrarySearchLease.version_id == old_id)).one()).expires_at = past
        session.get(RagLibraryJob, job.id).available_at = past
    result = env.worker.run_once()
    assert (result.outcome, result.kind) == ("completed", "cleanup")
    assert _points(env, HYBRID_STUDENT_COLLECTION, old_id) == 0
    assert _points(env, HYBRID_STUDENT_COLLECTION, new_id) > 0
    assert not (env.root / old_path).exists()


def test_a_reindex_cleans_up_the_old_vectors_but_keeps_the_shared_original(cleanup_env) -> None:
    env = cleanup_env
    resource_id = _private_resource(env)
    content = "intraocular pressure and the optic disc cup"
    source_id, path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content=content)
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        reindexed = repository.stage_reindex_version(actor=env.student, resource_id=resource_id, source_version_id=source_id)
        job_id = repository.accept_index_job(actor=env.student, resource_id=resource_id, version_id=reindexed.id).id
        reindexed_id = reindexed.id
    _run_claimed_index(env, job_id=job_id, content=content)
    assert _cleanup_job(env, source_id) is not None

    assert env.worker.run_once().outcome == "completed"

    assert _points(env, HYBRID_STUDENT_COLLECTION, source_id) == 0
    assert _points(env, HYBRID_STUDENT_COLLECTION, reindexed_id) > 0
    # The active reindexed version still references the same original.
    assert (env.root / path).exists()
    with env.factory.begin() as session:
        assert session.get(RagLibraryVersion, reindexed_id).original_relative_path == path


def test_resource_deletion_after_a_replacement_reuses_the_queued_cleanup(cleanup_env) -> None:
    env = cleanup_env
    resource_id = _private_resource(env)
    old_id, old_path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="rods and cones in the retina")
    new_id, new_path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="the cornea and the anterior chamber")
    queued = _cleanup_job(env, old_id)
    assert queued is not None

    with env.factory.begin() as session:
        jobs = LibraryRepository(session).request_resource_deletion(actor=env.student, resource_id=resource_id)
        returned = sorted((job.version_id, job.id) for job in jobs)
    assert old_id in {version_id for version_id, _ in returned} and new_id in {version_id for version_id, _ in returned}
    assert (old_id, queued.id) in returned

    assert env.worker.run_once().outcome == "completed"
    assert env.worker.run_once().outcome == "completed"

    assert _points(env, HYBRID_STUDENT_COLLECTION, old_id) == 0
    assert _points(env, HYBRID_STUDENT_COLLECTION, new_id) == 0
    assert not (env.root / old_path).exists() and not (env.root / new_path).exists()
    with env.factory.begin() as session:
        assert session.get(RagLibraryResource, resource_id).publication_state == "deleted"


# --- M13 T10 review fixes -------------------------------------------------


def _replaced_private_resource(env):
    resource_id = _private_resource(env)
    old_id, old_path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="the uvea iris ciliary body and choroid")
    new_id, new_path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="the vitreous humour fills the posterior chamber")
    return resource_id, old_id, old_path, new_id, new_path


@pytest.mark.parametrize(("dead_state", "failure_code", "attempts"), [
    ("failed", "attempt_budget_exhausted", 3),
    ("failed", "library_contract", 1),
    ("cancelled", "superseded_cleanup", 0),
])
def test_resource_deletion_requeues_a_dead_automatic_cleanup_and_finishes(cleanup_env, dead_state, failure_code, attempts) -> None:
    env = cleanup_env
    resource_id, old_id, old_path, new_id, new_path = _replaced_private_resource(env)
    queued = _cleanup_job(env, old_id)
    with env.factory.begin() as session:
        job = session.get(RagLibraryJob, queued.id)
        job.state, job.failure_code, job.attempts, job.available_at = dead_state, failure_code, attempts, utc_now()
        fence_before = job.lease_fence
    # A dead job is never claimed: the superseded version would stay
    # ``deletion_pending`` with its text, vectors and original forever.
    assert env.worker.run_once().outcome == "idle"

    with env.factory.begin() as session:
        jobs = LibraryRepository(session).request_resource_deletion(actor=env.student, resource_id=resource_id)
        revived = next(item for item in jobs if item.version_id == old_id)
        assert revived.id == queued.id
        assert (revived.state, revived.attempts, revived.failure_code, revived.lease_expires_at) == ("pending", 0, None, None)
        assert revived.lease_fence == fence_before + 1
        assert revived.available_at <= utc_now()

    assert env.worker.run_once().outcome == "completed"
    assert env.worker.run_once().outcome == "completed"
    assert env.worker.run_once().outcome == "idle"

    assert _points(env, HYBRID_STUDENT_COLLECTION, old_id) == 0
    assert _points(env, HYBRID_STUDENT_COLLECTION, new_id) == 0
    assert not (env.root / old_path).exists() and not (env.root / new_path).exists()
    with env.factory.begin() as session:
        old = session.get(RagLibraryVersion, old_id)
        assert (old.state, old.extracted_text, old.extraction_manifest, old.original_relative_path) == ("deleted", None, None, None)
        assert session.get(RagLibraryResource, resource_id).publication_state == "deleted"


def test_resource_deletion_keeps_a_live_cleanup_job_as_it_is(cleanup_env) -> None:
    env = cleanup_env
    resource_id, old_id, _, _, _ = _replaced_private_resource(env)
    queued = _cleanup_job(env, old_id)
    with env.factory.begin() as session:
        jobs = LibraryRepository(session).request_resource_deletion(actor=env.student, resource_id=resource_id)
        kept = next(item for item in jobs if item.version_id == old_id)
        assert (kept.id, kept.state, kept.lease_fence, kept.available_at) == (queued.id, "pending", queued.lease_fence, queued.available_at)


def test_a_revived_cleanup_still_waits_for_a_live_search_lease(cleanup_env) -> None:
    env = cleanup_env
    resource_id = _private_resource(env)
    old_id, _ = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="the conjunctiva lines the eyelids")
    with env.factory.begin() as session:
        LibraryRepository(session).acquire_search_lease(
            actor=env.student, resource_id=resource_id, version_id=old_id, holder="search-1", seconds=600,
        )
    _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="the sclera is the white outer coat")
    queued = _cleanup_job(env, old_id)
    with env.factory.begin() as session:
        session.get(RagLibraryJob, queued.id).state = "failed"
        lease_until = session.scalars(select(RagLibrarySearchLease.expires_at).where(RagLibrarySearchLease.version_id == old_id)).one()
    with env.factory.begin() as session:
        jobs = LibraryRepository(session).request_resource_deletion(actor=env.student, resource_id=resource_id)
        revived = next(item for item in jobs if item.version_id == old_id)
        assert revived.state == "pending" and revived.available_at >= lease_until > utc_now()


def test_an_older_reindex_finishing_late_never_replaces_or_cleans_a_newer_upload(cleanup_env) -> None:
    env = cleanup_env
    resource_id = _private_resource(env)
    content = "aqueous humour drains through the trabecular meshwork"
    source_id, source_path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content=content)
    # A reindex is staged (version 2) but its job has not run yet ...
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        reindexed = repository.stage_reindex_version(actor=env.student, resource_id=resource_id, source_version_id=source_id)
        reindex_job_id = repository.accept_index_job(actor=env.student, resource_id=resource_id, version_id=reindexed.id).id
        reindexed_id = reindexed.id
    # ... when the student uploads version 3, which finishes first.
    newer_id, newer_path = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="the optic chiasm crosses nasal fibres")
    with env.factory.begin() as session:
        assert session.get(RagLibraryVersion, reindexed_id).version_number < session.get(RagLibraryVersion, newer_id).version_number
        assert session.get(RagLibraryResource, resource_id).active_version_id == newer_id

    _run_claimed_index(env, job_id=reindex_job_id, content=content)

    # The newer upload stays active and is never queued for cleanup; the
    # stale reindex result is the one cleaned up.
    assert _cleanup_job(env, newer_id) is None
    stale_cleanup = _cleanup_job(env, reindexed_id)
    assert stale_cleanup is not None and stale_cleanup.state == "pending"
    with env.factory.begin() as session:
        assert session.get(RagLibraryResource, resource_id).active_version_id == newer_id
        assert session.get(RagLibraryVersion, newer_id).state == "active"
        assert session.get(RagLibraryVersion, reindexed_id).state == "deletion_pending"
        assert session.get(RagLibraryJob, reindex_job_id).state == "completed"

    while env.worker.run_once().outcome != "idle":
        pass

    assert _points(env, HYBRID_STUDENT_COLLECTION, newer_id) > 0
    assert _points(env, HYBRID_STUDENT_COLLECTION, reindexed_id) == 0
    assert _points(env, HYBRID_STUDENT_COLLECTION, source_id) == 0
    assert (env.root / newer_path).exists()
    assert not (env.root / source_path).exists()
    with env.factory.begin() as session:
        assert session.get(RagLibraryVersion, newer_id).state == "active"
        assert session.get(RagLibraryVersion, reindexed_id).state == "deleted"
        assert session.get(RagLibraryResource, resource_id).publication_state == "private"


def _upload_hybrid_version(env, *, resource_id, content: str):
    """Stage, index and complete one ``hybrid-v1`` private version with real hybrid points."""

    version_id = uuid4()
    relative, digest = env.originals.write_private_original(
        resource_id=resource_id, version_id=version_id, filename="notes.txt", content=content.encode(),
    )
    manifest = json.dumps({"format": "library-extraction-v2", "chunks": [{"index": 0, "page": 1, "text": content}]})
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        repository.stage_source_version(
            actor=env.student, resource_id=resource_id, version_id=version_id, index_profile=HYBRID_INDEX_PROFILE,
            draft=SourceVersionDraft(relative, digest, "notes.txt", "text/plain"),
        )
        job_id = repository.accept_index_job(actor=env.student, resource_id=resource_id, version_id=version_id).id
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        env.hybrid.upsert_verified(collection_name=HYBRID_STUDENT_COLLECTION, points=[HybridLibraryVectorPoint(
            id=uuid4(), dense=(0.1,) * VECTOR_SIZE, sparse_indices=(3, 7), sparse_values=(0.2, 0.4),
            payload={
                "resource_id": str(resource_id), "version_id": str(version_id), "text": content,
                "text_digest": _digest(content), "extraction_manifest_digest": _digest(manifest),
                "index_profile": HYBRID_INDEX_PROFILE, "embedding_model": HYBRID_MODEL,
                "embedding_model_revision": HYBRID_MODEL_REVISION, "course_ref": "course/a",
                "chapter_ref": None, "chunk_index": 0, "page": 1, "scope": "private", "owner_user_id": "student",
            },
        )])
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        claim = repository.claim_next_job(lease_seconds=60, allowed_job_ids=frozenset({job_id}))
        assert claim is not None and claim.id == job_id
        repository.record_extracted_text(job_id=claim.id, lease_fence=claim.lease_fence, draft=VersionDraft(content, _digest(content), manifest))
        repository.verify_claimed_index(job_id=claim.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content), index_profile=HYBRID_INDEX_PROFILE)
        repository.complete_job(job_id=claim.id, lease_fence=claim.lease_fence, indexed_text_digest=_digest(content), index_profile=HYBRID_INDEX_PROFILE)
    return version_id, relative


def test_a_hybrid_replacement_cleans_the_superseded_hybrid_points(cleanup_env) -> None:
    env = cleanup_env
    resource_id = _private_resource(env)
    old_id, old_path = _upload_hybrid_version(env, resource_id=resource_id, content="hybrid notes on the lacrimal gland")
    new_id, new_path = _upload_hybrid_version(env, resource_id=resource_id, content="hybrid notes on the extraocular muscles")
    assert _cleanup_job(env, old_id) is not None
    assert _points(env, HYBRID_STUDENT_COLLECTION, old_id) == 1

    result = env.hybrid_worker.run_once()

    assert (result.outcome, result.kind) == ("completed", "cleanup")
    assert _points(env, HYBRID_STUDENT_COLLECTION, old_id) == 0
    assert _points(env, HYBRID_STUDENT_COLLECTION, new_id) == 1
    assert not (env.root / old_path).exists() and (env.root / new_path).exists()
    with env.factory.begin() as session:
        assert session.get(RagLibraryVersion, old_id).state == "deleted"
        assert session.get(RagLibraryVersion, new_id).state == "active"


def test_a_cold_model_failure_gives_the_attempt_back_and_requeues_at_once(library_session) -> None:
    """2026-11-04: an attempt spent on a booting GPU is refunded; any other failure still counts."""

    session = library_session
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    repository = LibraryRepository(session)
    resource = repository.create_resource(actor=actor, draft=ResourceDraft("private", "course/a", None, "Notes", _digest("cold"), "private"))
    version = repository.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("private/x/y/c.txt", _digest("cold"), "c.txt", "text/plain"))
    job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id, max_attempts=1)
    first = repository.claim_next_job(lease_seconds=30)
    assert first is not None and first.attempts == 1
    repository.fail_job(job_id=job.id, lease_fence=first.lease_fence, failure_code="embedding_unavailable",
                        retryable=True, refund_attempt=True)
    row = session.get(RagLibraryJob, job.id)
    assert (row.state, row.attempts) == ("pending", 0) and row.available_at <= utc_now()
    second = repository.claim_next_job(lease_seconds=30)
    assert second is not None and second.attempts == 1, "a one-attempt job is still claimable"
    repository.fail_job(job_id=job.id, lease_fence=second.lease_fence, failure_code="embedding_unavailable", retryable=True)
    assert session.get(RagLibraryJob, job.id).state == "failed", "without the refund the budget is spent"


# B2 (release 2026-11-08): two first uploads under one key raced to the
# resource insert; the loser surfaced a raw IntegrityError (a 503).

def _first_upload_draft(request: str = "race-request") -> ResourceDraft:
    return ResourceDraft("private", "course/a", None, "Notes", _digest("race-src"), "private", "race-key", _digest(request))


def test_a_first_upload_that_loses_the_insert_race_replays_the_winner(migrated_native_schema) -> None:
    engine = migrated_native_schema
    with Session(engine) as session, session.begin():
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student')"))
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    winner: dict = {}

    with Session(engine) as session, session.begin():
        repository = LibraryRepository(session)
        real_scalar = session.scalar
        calls = {"n": 0}

        def scalar_after_a_concurrent_commit(statement, *args, **kwargs):
            # The loser's lookup runs, *then* the winner commits: exactly the
            # interleaving the unique key has to settle.
            calls["n"] += 1
            if calls["n"] == 1:
                with Session(engine) as other, other.begin():
                    winner["id"] = LibraryRepository(other).create_resource(actor=actor, draft=_first_upload_draft()).id
                return None
            return real_scalar(statement, *args, **kwargs)

        session.scalar = scalar_after_a_concurrent_commit  # type: ignore[method-assign]
        replayed = repository.create_resource(actor=actor, draft=_first_upload_draft())
        session.scalar = real_scalar  # type: ignore[method-assign]
        assert replayed.id == winner["id"]
        # The transaction is still usable after the rolled-back savepoint.
        assert session.execute(select(RagLibraryResource.id).where(RagLibraryResource.idempotency_key == "race-key")).scalar_one() == winner["id"]


def test_a_losing_first_upload_with_another_request_is_a_conflict_not_a_raw_error(migrated_native_schema) -> None:
    engine = migrated_native_schema
    with Session(engine) as session, session.begin():
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student')"))
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    with Session(engine) as session, session.begin():
        real_scalar = session.scalar
        calls = {"n": 0}

        def scalar_after_a_concurrent_commit(statement, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                with Session(engine) as other, other.begin():
                    LibraryRepository(other).create_resource(actor=actor, draft=_first_upload_draft("other-request"))
                return None
            return real_scalar(statement, *args, **kwargs)

        session.scalar = scalar_after_a_concurrent_commit  # type: ignore[method-assign]
        with pytest.raises(LibraryConflict, match="different request") as reused:
            LibraryRepository(session).create_resource(actor=actor, draft=_first_upload_draft())
        assert reused.value.code == "idempotency_key_reused"


def test_two_simultaneous_first_uploads_return_the_same_resource(migrated_native_schema) -> None:
    import threading

    engine = migrated_native_schema
    with Session(engine) as session, session.begin():
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student')"))
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    for attempt in range(5):
        barrier, results, errors = threading.Barrier(2), [], []
        draft = ResourceDraft("private", "course/a", None, "Notes", _digest("src"), "private",
                              f"simultaneous-{attempt}", _digest("request"))

        def upload() -> None:
            try:
                barrier.wait(timeout=5)
                # The upload path's own short transaction: a deadlock victim
                # runs again and replays the winner.
                results.append(run_retried_transaction(
                    lambda: Session(engine),
                    lambda session: LibraryRepository(session).create_resource(actor=actor, draft=draft).id,
                ))
            except Exception as error:  # pragma: no cover - asserted below
                errors.append(error)

        threads = [threading.Thread(target=upload) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert errors == [] and len(results) == 2 and results[0] == results[1]


def test_reindex_refuses_source_superseded_before_staging(cleanup_env):
    env = cleanup_env
    resource_id = _private_resource(env)
    old_id, _ = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="old content")
    _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="new content")
    with env.factory.begin() as session:
        with pytest.raises(LibraryConflict):
            LibraryRepository(session).stage_reindex_version(
                actor=env.student, resource_id=resource_id, source_version_id=old_id,
            )


def test_reindex_cannot_replace_upload_staged_before_it(cleanup_env):
    env = cleanup_env
    resource_id = _private_resource(env)
    source_id, _ = _upload_version(env, actor=env.student, resource_id=resource_id, scope="private", content="old content")
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        newer = repository.stage_source_version(actor=env.student, resource_id=resource_id,
            draft=SourceVersionDraft("private/newer.txt", _digest("new content"), "newer.txt", "text/plain"))
        newer_id = newer.id
        newer_job = repository.accept_index_job(actor=env.student, resource_id=resource_id, version_id=newer_id).id
        reindexed = repository.stage_reindex_version(actor=env.student, resource_id=resource_id, source_version_id=source_id)
        reindex_id = reindexed.id
        reindex_job = repository.accept_index_job(actor=env.student, resource_id=resource_id, version_id=reindex_id).id
    _run_claimed_index(env, job_id=newer_job, content="new content")
    _run_claimed_index(env, job_id=reindex_job, content="old content")
    with env.factory.begin() as session:
        assert session.get(RagLibraryResource, resource_id).active_version_id == newer_id
        assert session.get(RagLibraryVersion, reindex_id).state == "deletion_pending"


def test_cleanup_original_path_has_an_index(library_session):
    rows = library_session.execute(text("SHOW INDEX FROM rag_library_versions"))
    assert any(row.Column_name == "original_relative_path" and row.Seq_in_index == 1 for row in rows)


def test_fenced_job_locks_resource_and_version_before_job(library_session):
    from sqlalchemy import event

    repository = LibraryRepository(library_session)
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    resource = repository.create_resource(actor=actor,
        draft=ResourceDraft("private", "course/a", None, "Lock order", _digest("x"), "private"))
    version = repository.stage_source_version(actor=actor, resource_id=resource.id,
        draft=SourceVersionDraft("private/test/lock.txt", _digest("x"), "x.txt", "text/plain"))
    job = repository.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
    claim = repository.claim_next_job(lease_seconds=30)
    assert claim.id == job.id
    library_session.commit()
    locked = []
    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "FOR UPDATE" in statement.upper():
            locked.append(statement.lower())
    event.listen(library_session.bind, "before_cursor_execute", capture)
    try:
        repository.get_claimed_index_context(job_id=job.id, lease_fence=claim.lease_fence)
    finally:
        event.remove(library_session.bind, "before_cursor_execute", capture)
    assert "rag_library_resources" in locked[0]
    assert "rag_library_versions" in locked[1]
    assert "rag_library_jobs" in locked[2]


def test_claim_skips_locked_resource_and_locks_target_before_job(migrated_native_schema):
    from sqlalchemy import event

    engine = migrated_native_schema
    actor = LibraryActor("student", frozenset(), frozenset({"course/a"}))
    with Session(engine) as setup, setup.begin():
        setup.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student')"))
        repo = LibraryRepository(setup)
        ids = []
        for name in ("one", "two"):
            resource = repo.create_resource(actor=actor, draft=ResourceDraft("private", "course/a", None, name, _digest(name), "private"))
            version = repo.stage_source_version(actor=actor, resource_id=resource.id,
                draft=SourceVersionDraft(f"private/{name}.txt", _digest(name), name + ".txt", "text/plain"))
            job = repo.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
            ids.append((resource.id, job.id))
    locked_sql = []
    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "FOR UPDATE" in statement.upper():
            locked_sql.append(statement.lower())
    with Session(engine) as blocker, blocker.begin():
        blocker.execute(select(RagLibraryResource.id).where(RagLibraryResource.id == ids[0][0]).with_for_update()).one()
        event.listen(engine, "before_cursor_execute", capture)
        try:
            with Session(engine) as worker, worker.begin():
                claim = LibraryRepository(worker).claim_next_job(lease_seconds=30)
                assert claim is not None and claim.id == ids[1][1]
        finally:
            event.remove(engine, "before_cursor_execute", capture)
    assert "rag_library_resources" in locked_sql[-3]
    assert "rag_library_versions" in locked_sql[-2]
    assert "rag_library_jobs" in locked_sql[-1]
