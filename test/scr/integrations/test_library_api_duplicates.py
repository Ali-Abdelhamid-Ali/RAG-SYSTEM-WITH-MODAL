"""B3 (release 2026-11-08): the same private file staged twice is one resource.

Runs on the guarded disposable MariaDB schema: the unique content key, the
alias table and its cascade are what is under test.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryResourceKeyAlias
from scr.integrations.library_access import IsolatedLibraryRuntime
from scr.integrations.library_api import LibraryApiService, StudentFiles
from scr.stores.library.contracts import LibraryActor, identity_epoch_digest
from scr.stores.library.storage import LibraryOriginalStore

pytestmark = pytest.mark.non_rag_mariadb

COURSE = "course/duplicates"
CREATED = "2025-01-02 03:04:05.000000"
EPOCHS = {owner: identity_epoch_digest(owner_user_id=owner, created=CREATED) for owner in ("student", "other")}
STUDENT = LibraryActor("student", frozenset(), frozenset({COURSE}), identity_epoch=EPOCHS["student"])
OTHER = LibraryActor("other", frozenset(), frozenset({COURSE}), identity_epoch=EPOCHS["other"])


@pytest.fixture
def runtime(migrated_native_schema, tmp_path: Path) -> IsolatedLibraryRuntime:
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with factory.begin() as session:
        session.execute(text("INSERT IGNORE INTO tabUser (name) VALUES ('student'), ('other')"))
    return IsolatedLibraryRuntime(session_factory=factory, identity_resolver=object(),
                                  original_store=LibraryOriginalStore(tmp_path), site="raven.localhost",
                                  account_epoch_resolver=EPOCHS.__getitem__)


def _stage(runtime, *, key: str, content: bytes = b"the same notes", actor=STUDENT, filename="notes.txt"):
    return StudentFiles(runtime).stage(actor=actor, course_ref=COURSE, filename=filename,
                                       content_type="text/plain", content=content, idempotency_key=key)


def _files(runtime) -> int:
    return sum(1 for path in (runtime.original_store._root / "private").rglob("*") if path.is_file())


def _count(runtime, model) -> int:
    with runtime.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model))


def test_the_same_file_under_a_second_key_reuses_the_first_resource_without_bytes_or_gpu(runtime) -> None:
    first = _stage(runtime, key="raven-message-0001")
    second = _stage(runtime, key="mobile-upload-0001", filename="renamed.txt")
    assert (second.job_id, second.resource_id, second.version_id) == (first.job_id, first.resource_id, first.version_id)
    assert _files(runtime) == 1
    assert _count(runtime, RagLibraryResource) == 1
    assert _count(runtime, RagLibraryJob) == 1
    assert _count(runtime, RagLibraryResourceKeyAlias) == 1
    # A replay of the second key is idempotent too.
    assert _stage(runtime, key="mobile-upload-0001").job_id == first.job_id
    assert _count(runtime, RagLibraryResourceKeyAlias) == 1
    files = StudentFiles(runtime)
    for key in ("raven-message-0001", "mobile-upload-0001"):
        state = files.state_by_key(actor=STUDENT, idempotency_key=key)
        assert state is not None and state.status == "processing" and state.resource_id == first.resource_id
    # Another student's same bytes are another student's file.
    assert _stage(runtime, key="mobile-upload-0001", actor=OTHER).resource_id != first.resource_id
    assert files.state_by_key(actor=OTHER, idempotency_key="raven-message-0001") is None


def test_a_deleted_file_sent_again_is_a_new_upload(runtime) -> None:
    first = _stage(runtime, key="raven-message-0002")
    LibraryApiService(runtime).request_resource_deletion(actor=STUDENT, resource_id=first.resource_id)
    with runtime.session_factory() as session:
        assert session.get(RagLibraryResource, first.resource_id).private_content_key is None
    again = _stage(runtime, key="raven-message-0003")
    assert again.resource_id != first.resource_id and _files(runtime) == 2


def test_a_file_whose_indexing_failed_is_staged_afresh(runtime) -> None:
    first = _stage(runtime, key="raven-message-0004")
    with runtime.session_factory.begin() as session:
        session.get(RagLibraryJob, first.job_id).state = "failed"
    again = _stage(runtime, key="raven-message-0005")
    assert again.resource_id != first.resource_id
    with runtime.session_factory() as session:
        assert session.get(RagLibraryResource, first.resource_id).private_content_key is None
        assert session.get(RagLibraryResource, again.resource_id).private_content_key is not None


def test_an_explicit_replacement_stages_a_new_version_of_the_same_file(runtime) -> None:
    """B11: ``replace_file_id`` names the file; the key follows the new content."""
    from scr.stores.library.contracts import private_content_key

    first = _stage(runtime, key="raven-message-0010", content=b"version one")
    replaced = StudentFiles(runtime).stage(actor=STUDENT, course_ref=COURSE, filename="notes.txt",
                                           content_type="text/plain", content=b"version two",
                                           idempotency_key="raven-message-0011", replace_file_id=first.resource_id)
    assert replaced.resource_id == first.resource_id and replaced.version_id != first.version_id
    assert _count(runtime, RagLibraryResource) == 1 and _count(runtime, RagLibraryJob) == 2
    with runtime.session_factory() as session:
        assert session.get(RagLibraryResource, first.resource_id).private_content_key == private_content_key(
            owner_user_id="student", course_ref=COURSE,
            original_digest=__import__("hashlib").sha256(b"version two").hexdigest())
    # Another student's file is never replaced.
    from scr.stores.library.contracts import LibraryAccessDenied
    with pytest.raises(LibraryAccessDenied):
        StudentFiles(runtime).stage(actor=OTHER, course_ref=COURSE, filename="notes.txt", content_type="text/plain",
                                    content=b"hijack", idempotency_key="raven-message-0012",
                                    replace_file_id=first.resource_id)
