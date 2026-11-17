"""Exact native prompt access provenance survives a real MariaDB delivery retry."""
from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.schemas.native_library import NativeAnswerDecision
from scr.shared.lms_access import LMS_ACCESS_CONTRACT, LmsSourceLessons
from scr.stores.access import StudentAccessContext
from scr.stores.library.retrieval_context import SOURCE_GROUNDED_PROMPT_VERSION


@pytest.mark.non_rag_mariadb
def test_native_answer_and_lesson_evidence_commit_atomically_and_legacy_rows_stay_unknown(migrated_native_schema):
    job_id = uuid4()
    access = StudentAccessContext("synthetic.student@example.invalid", "student", (), identity_epoch="a" * 64)
    groups = (LmsSourceLessons("Synthetic native course", ("Synthetic lesson / العربية",)),)
    decision = NativeAnswerDecision(outcome="model", finish_reason="stop", citation_status="valid",
        valid_citation_count=1, unknown_citation_count=0, source_count=1, threshold_status="not_configured",
        post_processing_status="vector_baseline", query_status="deterministic_baseline", fallback_status="none",
        prompt_version=SOURCE_GROUNDED_PROMPT_VERSION, lms_access_contract=LMS_ACCESS_CONTRACT, lms_source_lessons=groups)
    content = "Synthetic persisted answer."
    with Session(migrated_native_schema) as session, session.begin():
        repository = RagChatJobRepository(session)
        repository.accept_native_answer_in_transaction(access=access, job_id=job_id, site="synthetic.test",
            channel_id="native-lms-" + job_id.hex, question_message_id="question-" + job_id.hex, source_revision=1,
            question="Synthetic question", question_digest=sha256(b"Synthetic question").hexdigest(),
            raven_reply_message_id=None, global_queue_limit=100, owner_queue_limit=100)
        generation = repository.claim_next_generation(lease_seconds=30, native_only=True)
        assert generation.id == job_id
        repository.mark_generation_started(job_id=job_id, lease_fence=generation.lease_fence)
        repository.persist_native_answer_if_fenced(job_id=job_id, lease_fence=generation.lease_fence,
            access=access, content=content, answer_decision=decision)
    with Session(migrated_native_schema) as session, session.begin():
        repository = RagChatJobRepository(session)
        delivery = repository.claim_next_delivery(lease_seconds=30, native_only=True)
        assert delivery.id == job_id
        fence = delivery.lease_fence
        assert repository.load_native_answer_for_delivery(job_id=job_id, lease_fence=fence) == content
        assert repository.load_native_answer_lms_provenance_for_delivery(job_id=job_id, lease_fence=fence) == groups
        assert repository.load_native_answer_lms_provenance_for_delivery(job_id=job_id, lease_fence=fence + 1) is None
    with Session(migrated_native_schema) as session, session.begin():
        row = session.get(RagChatJob, job_id)
        assert row.answer_content == content and row.answer_decision_json == decision.canonical_json
        row.answer_decision_json = replace(decision, lms_access_contract=None, lms_source_lessons=None).canonical_json
    with Session(migrated_native_schema) as session:
        repository = RagChatJobRepository(session)
        assert repository.load_native_answer_for_delivery(job_id=job_id, lease_fence=fence) == content
        assert repository.load_native_answer_lms_provenance_for_delivery(job_id=job_id, lease_fence=fence) is None
