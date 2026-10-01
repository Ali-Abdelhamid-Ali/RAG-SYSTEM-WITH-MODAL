"""Mirrors durable ledger fields in ``scr/DB/models/rag_chat_job.py``."""
from __future__ import annotations

from scr.DB.models.rag_chat_job import RagChatJob


def test_native_job_model_keeps_revision_content_and_lease_fields() -> None:
    fields = set(RagChatJob.__table__.c.keys())
    assert {
        "id", "job_key", "source_revision", "question_digest", "request_id", "trace_id", "traceparent", "answer_content",
        "raven_reply_message_id", "state", "lease_fence", "available_at", "accepted_at",
    } <= fields
    indexes = {index.name for index in RagChatJob.__table__.indexes}
    assert {"ix_rag_chat_jobs_claim_generation", "ix_rag_chat_jobs_claim_delivery"} <= indexes
