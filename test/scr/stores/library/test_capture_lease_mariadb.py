"""Real SQL lease boundary proof; never uses the running application database."""
from datetime import timedelta
from hashlib import sha256
import json

import pytest
from sqlalchemy.orm import Session

from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibrarySearchLease
from scr.stores.library.contracts import LibraryActor, LibraryConflict, ResourceDraft, SourceVersionDraft, VersionDraft
from scr.stores.library.core import LibraryRepository
from scr.stores.library.management import LibraryManagementService, LibrarySearchCandidate


def digest(value):
    return sha256(value.encode()).hexdigest()


@pytest.mark.non_rag_mariadb
def test_capture_snapshot_survives_unpublish_but_not_expiry_or_release(migrated_native_schema):
    engine = migrated_native_schema
    actor = LibraryActor("synthetic.reviewer@example.invalid", frozenset({"moderator"}), frozenset({"course/capture"}))
    chunking = {
        "algorithm": "sentence-window-semantic-v2",
        "policy": {"min_tokens": 1, "max_tokens": 10, "distance_threshold": 0.5,
                   "window_sentences": 1, "batch_size": 1, "max_units": 1,
                   "max_characters": 100, "semantic": True, "timeout_seconds": 1.0},
        "embedding_revision": "embedding", "tokenizer_revision": "tokenizer",
    }
    fingerprint = digest(json.dumps(chunking, sort_keys=True))
    manifest = json.dumps({"format": "library-extraction-v2", "chunks": [{
        "index": 0, "text": " retained text ", "chunking": chunking,
        "chunking_fingerprint": fingerprint, "token_count": 2, "boundary_reason": "document_end",
    }]})
    with Session(engine) as session, session.begin():
        repo = LibraryRepository(session)
        resource = repo.create_resource(actor=actor, draft=ResourceDraft("public", "course/capture", None, "Capture", digest("source"), "academic_ephemeral"))
        version = repo.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("academic/capture/source.txt", digest("source"), "source.txt", "text/plain"))
        job = repo.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
        claimed = repo.claim_next_job(lease_seconds=60)
        assert claimed.id == job.id
        repo.record_extracted_text(job_id=job.id, lease_fence=claimed.lease_fence, draft=VersionDraft(" retained text ", digest(" retained text "), manifest))
        repo.complete_job(job_id=job.id, lease_fence=claimed.lease_fence, indexed_text_digest=digest(" retained text "))
        repo.activate_version(actor=actor, resource_id=resource.id, version_id=version.id)
        lease = repo.acquire_search_lease(actor=actor, resource_id=resource.id, version_id=version.id, holder="capture-test", seconds=720)
        candidate = LibrarySearchCandidate(resource.id, version.id, "course/capture", None, "public", lease)
        repo.unpublish_resource(actor=actor, resource_id=resource.id)
        cleanup = repo.request_version_cleanup(actor=actor, resource_id=resource.id, version_id=version.id)
        assert resource.active_version_id is None and version.state == "deletion_pending"
        assert cleanup.available_at > cleanup.created_at
    service = LibraryManagementService(lambda: Session(engine))
    kwargs = {"candidate": candidate, "holder": "capture-test", "chunk_indices": (0,)}
    proof = service.get_search_capture_chunk_provenance(**kwargs)
    assert proof[0].text_sha256 == digest(" retained text ")
    assert proof[0].chunk_policy_sha256 == fingerprint
    assert proof[0].extraction_manifest_sha256 == digest(manifest)
    with pytest.raises(LibraryConflict, match="lease is not live"):
        service.get_search_capture_chunk_provenance(**{**kwargs, "holder": "wrong-holder"})
    with Session(engine) as session, session.begin():
        session.get(RagLibrarySearchLease, lease.id).expires_at = utc_now() - timedelta(seconds=1)
    with pytest.raises(LibraryConflict, match="lease is not live"):
        service.get_search_capture_chunk_provenance(**kwargs)
    service.release_search_candidate(lease_id=lease.id, holder="capture-test")
    with pytest.raises(LibraryConflict, match="lease is not live"):
        service.get_search_capture_chunk_provenance(**kwargs)


@pytest.mark.non_rag_mariadb
def test_a_cleanup_racing_a_bulk_lease_waits_and_then_defers_past_it(migrated_native_schema):
    """B1: the bulk lease holds shared locks; a concurrent cleanup waits, then sees the lease."""
    import threading

    engine = migrated_native_schema
    actor = LibraryActor("synthetic.reviewer@example.invalid", frozenset({"moderator"}), frozenset({"course/race"}))
    with Session(engine) as session, session.begin():
        repo = LibraryRepository(session)
        resource = repo.create_resource(actor=actor, draft=ResourceDraft("public", "course/race", None, "Race", digest("race"), "academic_ephemeral"))
        version = repo.stage_source_version(actor=actor, resource_id=resource.id, draft=SourceVersionDraft("academic/race/source.txt", digest("race"), "source.txt", "text/plain"))
        job = repo.accept_index_job(actor=actor, resource_id=resource.id, version_id=version.id)
        claimed = repo.claim_next_job(lease_seconds=60)
        assert claimed.id == job.id
        repo.record_extracted_text(job_id=job.id, lease_fence=claimed.lease_fence, draft=VersionDraft("race text", digest("race text")))
        repo.complete_job(job_id=job.id, lease_fence=claimed.lease_fence, indexed_text_digest=digest("race text"))
        repo.activate_version(actor=actor, resource_id=resource.id, version_id=version.id)
        resource_id, version_id = resource.id, version.id

    lease_session = Session(engine)
    lease_session.begin()
    leases = LibraryRepository(lease_session).acquire_search_leases(
        actor=actor, pairs=[(resource_id, version_id)], holder="race-search", seconds=600)
    outcome: dict = {}

    def cleanup() -> None:
        try:
            with Session(engine) as session, session.begin():
                repo = LibraryRepository(session)
                repo.unpublish_resource(actor=actor, resource_id=resource_id)
                job = repo.request_version_cleanup(actor=actor, resource_id=resource_id, version_id=version_id)
                outcome["available_at"], outcome["created_at"] = job.available_at, job.created_at
        except Exception as error:  # pragma: no cover - reported below
            outcome["error"] = error

    worker = threading.Thread(target=cleanup)
    worker.start()
    worker.join(timeout=1.0)
    assert worker.is_alive(), "the cleanup must wait for the uncommitted shared lease locks"
    lease_session.commit()
    lease_session.close()
    worker.join(timeout=30)
    assert not worker.is_alive() and "error" not in outcome
    assert outcome["available_at"] >= outcome["created_at"] + timedelta(seconds=500)
    assert leases[resource_id].version_id == version_id
    service = LibraryManagementService(lambda: Session(engine))
    assert service.release_search_candidates(holder="race-search") == 1
