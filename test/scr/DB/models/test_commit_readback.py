"""Synthetic storage smoke for active non-RAG tables on disposable MariaDB.

This directly constructs ORM rows to prove DDL/type/constraint roundtrips only.
It is not evidence of runtime writers or provider-reported usage. No retrieval
rows are manufactured because retrieval runtime is RAG-only.
"""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.models import MessageFeedback, RagChatJob, UserMemoryFact


@pytest.mark.non_rag_mariadb
def test_active_native_columns_commit_and_read_back_on_disposable_mariadb(migrated_native_schema) -> None:
    now = datetime(2026, 9, 30, 12, 0, 0)
    # ``model_runs``, ``chat_events`` and ``training_examples`` were dropped
    # in M8.2 (2026-10-12); their rows left this smoke with them.
    ids = {name: uuid4() for name in ("job", "fact", "state", "feedback")}
    keys = {name: (uuid4().hex * 2) for name in ("job", "fact", "state", "feedback")}
    with Session(migrated_native_schema) as session:
        session.add_all([
            RagChatJob(id=ids["job"], job_key=keys["job"], kind="answer", owner_user_id="synthetic.student@example.invalid", site="synthetic.test", channel_id="thread-1", question_message_id="question-1", source_revision=1, question="synthetic question", question_digest="b" * 64, request_id="01234567-89ab-4def-8123-456789abcdef", trace_id="0123456789abcdef0123456789abcdef", traceparent="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01", raven_reply_message_id="reply-1", answer_content="synthetic answer", answer_content_digest="c" * 64, summary_coalesce_version=2, state="delivered", attempts=1, lease_fence=3, available_at=now, accepted_at=now, updated_at=now, completed_at=now),
            UserMemoryFact(id=ids["fact"], user_id="synthetic.student@example.invalid", approved_by_user_id="synthetic.reviewer@example.invalid", record_type="approved_fact", raven_site="synthetic.test", raven_channel_id="thread-1", raven_source_message_id="question-1", raven_provenance_key=keys["fact"], kind="preference", content="synthetic preference", approved_at=now, last_used_at=now, expires_at=now),
            UserMemoryFact(id=ids["state"], user_id="synthetic.student@example.invalid", record_type="conversation_state", raven_site="synthetic.test", raven_channel_id="thread-1", raven_provenance_key=keys["state"], kind="preference", display_title="Synthetic title", title_source="generated", summary="Synthetic summary", summary_version=2, summary_token_count=7, summary_watermark_message_id="reply-1", state_updated_at=now),
            MessageFeedback(id=ids["feedback"], raven_owner_user_id="synthetic.student@example.invalid", raven_site="synthetic.test", raven_channel_id="thread-1", raven_message_id="reply-1", raven_provenance_key=keys["feedback"], feedback="like", reason_code="accurate", detail="synthetic detail", suggested_answer="synthetic correction", created_at=now, updated_at=now),
        ])
        session.commit()
    with Session(migrated_native_schema) as session:
        job = session.get(RagChatJob, ids["job"])
        fact = session.get(UserMemoryFact, ids["fact"])
        state = session.get(UserMemoryFact, ids["state"])
        feedback = session.get(MessageFeedback, ids["feedback"])
        assert job and (job.source_revision, job.request_id, job.trace_id, job.traceparent, job.answer_content_digest) == (1, "01234567-89ab-4def-8123-456789abcdef", "0123456789abcdef0123456789abcdef", "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01", "c" * 64)
        assert fact and fact.content == "synthetic preference" and fact.approved_by_user_id
        assert state and state.summary_version == 2 and state.summary_watermark_message_id == "reply-1"
        assert feedback and feedback.suggested_answer == "synthetic correction" and feedback.message_id is None
