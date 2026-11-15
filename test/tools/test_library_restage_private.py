"""``tools/library_restage_private.py`` (B8, release 2026-11-08) on the disposable MariaDB."""
from __future__ import annotations

from hashlib import sha256
import io
import json
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.integrations.library_access import IsolatedLibraryRuntime
from scr.integrations.library_api import StudentFiles
from scr.stores.library.contracts import LibraryActor, VersionDraft, identity_epoch_digest
from scr.stores.library.core import LibraryRepository
from scr.stores.library.storage import LibraryOriginalStore
from tools import library_restage_private as tool


COURSE = "course/restage"
EPOCH = identity_epoch_digest(owner_user_id="student", created="2025-01-02 03:04:05.000000")
IDENTITY = {"student": EPOCH}.__getitem__
STUDENT = LibraryActor("student", frozenset(), frozenset({COURSE}), identity_epoch=EPOCH)


@pytest.fixture
def library(migrated_native_schema, tmp_path: Path):
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with factory.begin() as session:
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student')"))
    originals = LibraryOriginalStore(tmp_path)
    return factory, originals, IsolatedLibraryRuntime(session_factory=factory, identity_resolver=object(),
                                                      original_store=originals, site="raven.localhost",
                                                      account_epoch_resolver={"student": EPOCH}.__getitem__)


def _active_private_file(factory, runtime, *, key: str, content: bytes):
    accepted = StudentFiles(runtime).stage(actor=STUDENT, course_ref=COURSE, filename="notes.txt",
                                           content_type="text/plain", content=content, idempotency_key=key)
    text_value = content.decode()
    with factory.begin() as session:
        repository = LibraryRepository(session)
        claim = repository.claim_next_job(lease_seconds=60)
        assert claim is not None and claim.id == accepted.job_id
        repository.record_extracted_text(job_id=claim.id, lease_fence=claim.lease_fence,
                                         draft=VersionDraft(text_value, sha256(content).hexdigest()))
        repository.verify_claimed_index(job_id=claim.id, lease_fence=claim.lease_fence,
                                        indexed_text_digest=sha256(content).hexdigest())
        repository.complete_job(job_id=claim.id, lease_fence=claim.lease_fence,
                                indexed_text_digest=sha256(content).hexdigest())
    return accepted


@pytest.mark.non_rag_mariadb
def test_without_yes_it_only_counts(library) -> None:
    factory, originals, runtime = library
    _active_private_file(factory, runtime, key="restage-test-key-0001", content=b"first notes")
    out = io.StringIO()
    assert tool.main([], stdout=out, session_factory=factory, originals=originals) == tool.EXIT_OK
    assert json.loads(out.getvalue()) == {"dry_run": True, "pending": 1, "batch": 20, "revision": tool.RESTAGE_REVISION}
    with factory() as session:
        assert session.scalar(select(RagLibraryVersion).where(RagLibraryVersion.idempotency_key == tool.RESTAGE_REVISION)) is None


@pytest.mark.non_rag_mariadb
def test_yes_stages_each_file_once_from_a_verified_copy_of_its_original(library) -> None:
    factory, originals, runtime = library
    first = _active_private_file(factory, runtime, key="restage-test-key-0002", content=b"first notes")
    _active_private_file(factory, runtime, key="restage-test-key-0003", content=b"second notes")
    out = io.StringIO()
    assert tool.main(["--yes", "--batch", "1"], stdout=out, session_factory=factory, originals=originals,
                     site="raven.localhost", identity_resolver=IDENTITY) == tool.EXIT_OK
    assert json.loads(out.getvalue())["staged"] == 1
    assert tool.main(["--yes"], stdout=io.StringIO(), session_factory=factory, originals=originals,
                     site="raven.localhost", identity_resolver=IDENTITY) == tool.EXIT_OK
    assert tool.count_pending(factory) == 0
    with factory() as session:
        restaged = list(session.scalars(select(RagLibraryVersion).where(
            RagLibraryVersion.idempotency_key == tool.RESTAGE_REVISION)))
        assert len(restaged) == 2
        for version in restaged:
            assert version.extracted_text is None and version.extraction_manifest is None
            assert version.state == "staged" and version.index_profile == "hybrid-v1"
            copy = originals.read_original(relative_path=version.original_relative_path, max_bytes=1024)
            assert sha256(copy).hexdigest() == version.original_digest
            assert f"/{version.id}/" in version.original_relative_path
            job = session.scalar(select(RagLibraryJob).where(RagLibraryJob.version_id == version.id))
            assert job is not None and job.kind == "index" and job.state == "pending"
        # The file is still answered from its active version meanwhile.
        assert session.get(RagLibraryResource, first.resource_id).active_version_id == first.version_id
    # A third run finds nothing to do.
    out = io.StringIO()
    tool.main(["--yes"], stdout=out, session_factory=factory, originals=originals,
              site="raven.localhost", identity_resolver=IDENTITY)
    assert json.loads(out.getvalue())["staged"] == 0


@pytest.mark.non_rag_mariadb
def test_a_tampered_original_is_refused_and_nothing_is_staged(library) -> None:
    factory, originals, runtime = library
    accepted = _active_private_file(factory, runtime, key="restage-test-key-0004", content=b"honest notes")
    with factory() as session:
        path = session.get(RagLibraryVersion, accepted.version_id).original_relative_path
    (originals._root / path).write_bytes(b"tampered")
    report = tool.restage_private_files(factory, originals, batch=5, site="raven.localhost", identity_resolver=IDENTITY)
    assert report.staged == [] and report.failed == {str(accepted.resource_id): "source_digest_mismatch"}
    with factory() as session:
        assert session.scalar(select(RagLibraryVersion).where(RagLibraryVersion.idempotency_key == tool.RESTAGE_REVISION)) is None


def test_the_batch_setting_is_validated() -> None:
    assert tool.restage_batch_from_environment({}) == 20
    for bad in ("0", "201", "x"):
        with pytest.raises(ValueError, match="RAVEN_LIBRARY_RESTAGE_BATCH"):
            tool.restage_batch_from_environment({"RAVEN_LIBRARY_RESTAGE_BATCH": bad})
