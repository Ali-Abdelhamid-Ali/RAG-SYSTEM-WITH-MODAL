"""B9 (release 2026-11-08): an answer accepted with the files it waits for.

Real MariaDB only: acceptance with ``pending_file_keys``, its idempotent
replay (also after the dispatcher widened the job), the ``file_staging``
queue wait kept across claims, and the fenced widening of the selection.
"""

from __future__ import annotations

from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import (
    FILE_STAGING_FAILURE_KIND,
    MODEL_WAIT_FAILURE_KINDS,
    QUEUE_WAIT_FAILURE_KINDS,
    JobConflict,
    JobLeaseLost,
    RagChatJobRepository,
)
from scr.DB.models import RagChatJob
from scr.DB.schemas.native_library import (
    NativeLibraryCourseSelection, NativeLibrarySelection, widen_selection_with_files,
)
from scr.DB.schemas.pending_files import decode_pending_file_keys, encode_pending_file_keys
from scr.stores.access import StudentAccessContext

pytestmark = pytest.mark.non_rag_mariadb

KEYS = ("raven-file-message-0001", "raven-file-message-0002")
COURSE = "course/" + "f" * 64
OWN = UUID("00000000-0000-4000-8000-0000000000a1")
STAGED = (UUID("00000000-0000-4000-8000-0000000000b1"), UUID("00000000-0000-4000-8000-0000000000b2"))


def _selection(*courses: str) -> NativeLibrarySelection:
    return NativeLibrarySelection.from_course_selections(course_selections=tuple(
        NativeLibraryCourseSelection.from_values(course_ref=course, chapter_refs=("academic:files",),
                                                 private_resource_ids=(OWN,))
        for course in courses
    ))


def _accept(repository: RagChatJobRepository, job_id: UUID, **overrides):
    question = "what do my notes say about glaucoma?"
    values = dict(
        access=StudentAccessContext("files.student@example.invalid", "student", ()),
        job_id=job_id, site="synthetic-files.test", channel_id=f"dm-{job_id.hex}",
        question_message_id=f"q-{job_id.hex}", source_revision=0, question=question,
        question_digest=sha256(question.encode()).hexdigest(), raven_reply_message_id=None,
        global_queue_limit=100, owner_queue_limit=100, library_selection=_selection(COURSE),
        pending_file_keys=KEYS,
    )
    values.update(overrides)
    return repository.accept_native_answer_in_transaction(**values)


def test_file_staging_is_a_queue_wait_but_not_a_model_wait(migrated_native_schema) -> None:
    del migrated_native_schema  # the vocabulary only; the module is MariaDB-marked
    assert FILE_STAGING_FAILURE_KIND in QUEUE_WAIT_FAILURE_KINDS
    assert FILE_STAGING_FAILURE_KIND not in MODEL_WAIT_FAILURE_KINDS
    assert QUEUE_WAIT_FAILURE_KINDS == MODEL_WAIT_FAILURE_KINDS | {FILE_STAGING_FAILURE_KIND}


def test_acceptance_stores_the_keys_and_replays_only_the_same_keys(migrated_native_schema) -> None:
    job_id = uuid4()
    with Session(migrated_native_schema) as session, session.begin():
        repository = RagChatJobRepository(session)
        job = _accept(repository, job_id)
        assert decode_pending_file_keys(job.pending_file_keys_json) == KEYS
        assert _accept(repository, job_id).id == job_id  # idempotent replay
        with pytest.raises(JobConflict):
            _accept(repository, job_id, pending_file_keys=KEYS[:1])
        with pytest.raises(JobConflict):
            _accept(repository, job_id, pending_file_keys=())
    with Session(migrated_native_schema) as session:
        assert session.get(RagChatJob, job_id).pending_file_keys_json == encode_pending_file_keys(KEYS)


@pytest.mark.parametrize("overrides", [
    {"library_selection": _selection(COURSE, "course/" + "e" * 64)},  # two chosen courses
    {"library_selection": None},
    {"library_selection": None, "assistant_turn": True},
])
def test_waiting_for_files_needs_exactly_one_chosen_course(migrated_native_schema, overrides) -> None:
    job_id = uuid4()
    with Session(migrated_native_schema) as session, session.begin():
        with pytest.raises(ValueError):
            _accept(RagChatJobRepository(session), job_id, **overrides)
        assert session.get(RagChatJob, job_id) is None


def test_the_wait_survives_claims_and_the_ready_files_widen_the_selection_under_the_fence(migrated_native_schema) -> None:
    job_id = uuid4()
    access = StudentAccessContext("files.student@example.invalid", "student", (), identity_epoch="a" * 64)
    with Session(migrated_native_schema) as session, session.begin():
        accepted = _accept(RagChatJobRepository(session), job_id, access=access)
        version = accepted.rag_library_selection_version
        accepted_digest = accepted.rag_library_selection_digest
    with Session(migrated_native_schema) as session, session.begin():
        repository = RagChatJobRepository(session)
        claim = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert claim is not None and claim.id == job_id
        assert claim.pending_file_keys_json == encode_pending_file_keys(KEYS)
        repository.reschedule_pre_dispatch(
            job_id=job_id, lease_fence=claim.lease_fence, delay_seconds=0, failure_kind=FILE_STAGING_FAILURE_KIND,
            counts_as_provider_rejection=False, max_provider_rejections=3, max_pre_dispatch_elapsed_seconds=900,
        )
    with Session(migrated_native_schema) as session, session.begin():
        repository = RagChatJobRepository(session)
        again = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert again is not None and again.id == job_id
        # Kept across the claim, like a model wait.
        assert again.failure_kind == FILE_STAGING_FAILURE_KIND
        widened = widen_selection_with_files(_selection(COURSE), STAGED)
        with pytest.raises(JobLeaseLost):
            repository.widen_pending_file_selection_if_fenced(
                job_id=job_id, lease_fence=claim.lease_fence, expected_selection_digest=accepted_digest,
                selection=widened,
            )
        with pytest.raises(JobConflict):
            repository.widen_pending_file_selection_if_fenced(
                job_id=job_id, lease_fence=again.lease_fence, expected_selection_digest="0" * 64, selection=widened,
            )
        repository.widen_pending_file_selection_if_fenced(
            job_id=job_id, lease_fence=again.lease_fence, expected_selection_digest=accepted_digest, selection=widened,
        )
        with pytest.raises(JobConflict):  # nothing is pending any more
            repository.widen_pending_file_selection_if_fenced(
                job_id=job_id, lease_fence=again.lease_fence, expected_selection_digest=widened.digest,
                selection=widened,
            )
        repository.mark_generation_started(job_id=job_id, lease_fence=again.lease_fence)
    with Session(migrated_native_schema) as session, session.begin():
        stored = session.get(RagChatJob, job_id)
        assert (stored.rag_library_selection_json, stored.rag_library_selection_digest) == (
            widened.canonical_json, widened.digest)
        assert stored.pending_file_keys_json is None
        # The conversation's material epoch is untouched: the files are this question's.
        assert stored.rag_library_selection_version == version
        assert stored.failure_kind is None  # the job runs: no longer waiting
        # Student-modes plan 2026-11-09: the question is answered from exactly the sent files.
        assert set(widened.course_selections[0].private_resource_ids) == {*map(str, STAGED)}
        # The same question replayed after the widening is the same job, not a conflict.
        assert _accept(RagChatJobRepository(session), job_id, access=access).id == job_id
