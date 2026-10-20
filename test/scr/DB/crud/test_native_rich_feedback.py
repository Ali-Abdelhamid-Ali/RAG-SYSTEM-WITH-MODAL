"""Rich native feedback uses the real writer and revision conflict function offline."""
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from scr.DB.crud.answer_read_model import native_feedback_cursor_decision
from scr.DB.crud.conversation_activity import NativeConversationActivityRepository, ConversationActivityConflict
from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.schemas.conversation_activity import NativeMessageFeedbackUpsert
from ._native_rows import verified_source


def fixture(monkeypatch):
    source = verified_source(owner="synthetic.student@example.invalid", channel="thread-rich", message_id="reply",
                             content="Synthetic answer", role="assistant")
    stored = MessageFeedback(chat_id=None, message_id=None, raven_owner_user_id=source.owner_user_id,
        raven_site=source.site, raven_channel_id=source.conversation_channel_id, raven_message_id=source.message_id)
    queued = []
    monkeypatch.setattr("scr.DB.crud.conversation_activity.enqueue_feedback", lambda *args, **kwargs: queued.append(kwargs))
    repository = NativeConversationActivityRepository(SimpleNamespace(scalar=lambda statement: stored))
    class Delivered:
        revision, digest = None, None
        def require_delivered_answer(self, **kwargs): return SimpleNamespace(job_id="verified-job")
        def advance_native_feedback_cursor(self, *, binding, revision, digest):
            status, current = native_feedback_cursor_decision(self.revision, self.digest, revision, digest)
            if status == "applied": self.revision, self.digest = revision, digest
            return {"status": status, "current_revision": current}
    return repository, source, stored, Delivered(), queued


def test_rich_revision_updates_every_field_duplicate_is_idempotent_and_same_revision_changed_detail_conflicts(monkeypatch):
    repository, source, stored, verifier, queued = fixture(monkeypatch)
    payload = NativeMessageFeedbackUpsert(native_source_revision=1, feedback="dislike", reason_code="inaccurate",
        detail="Synthetic reason", suggested_answer="Synthetic correction")
    result = repository.set_feedback(source=source, payload=payload, delivered_answers=verifier)
    assert result["native_source_status"] == "applied"
    assert (stored.feedback, stored.reason_code, stored.detail, stored.suggested_answer) == (
        "dislike", "inaccurate", "Synthetic reason", "Synthetic correction")
    assert repository.set_feedback(source=source, payload=payload, delivered_answers=verifier)["native_source_status"] == "duplicate"
    assert len(queued) == 1
    for field, value in (("detail", "Different reason"), ("reason_code", "other"), ("suggested_answer", "Different correction")):
        with pytest.raises(ConversationActivityConflict, match="cursor"):
            repository.set_feedback(source=source, payload=payload.model_copy(update={field: value}), delivered_answers=verifier)
    assert len(queued) == 1
    assert stored.detail == "Synthetic reason"
    newer = payload.model_copy(update={"native_source_revision": 2, "detail": "Newer reason"})
    assert repository.set_feedback(source=source, payload=newer, delivered_answers=verifier)["native_source_status"] == "applied"
    assert stored.detail == "Newer reason" and len(queued) == 2
    assert repository.set_feedback(source=source, payload=payload, delivered_answers=verifier)["native_source_status"] == "stale"
    assert stored.detail == "Newer reason"


def test_rating_only_native_retry_preserves_historical_digest(monkeypatch):
    repository, source, stored, verifier, queued = fixture(monkeypatch)
    payload = NativeMessageFeedbackUpsert(native_source_revision=4, feedback="like")
    verifier.revision = 4
    verifier.digest = sha256(json.dumps([source.owner_user_id, source.site, source.conversation_channel_id,
        source.message_id, "like"], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    assert repository.set_feedback(source=source, payload=payload, delivered_answers=verifier)["native_source_status"] == "duplicate"
    assert queued == []


@pytest.mark.non_rag_mariadb
def test_real_native_rich_feedback_revision_retry_and_conflict_are_atomic(migrated_native_schema):
    from uuid import uuid4
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from scr.DB.crud.answer_read_model import AnswerReadModel
    from scr.DB.models.rag_chat_job import RagChatJob
    from ._native_rows import seed_delivered_native_answer
    channel = "native-rich-" + uuid4().hex
    source = verified_source(owner="synthetic.student@example.invalid", channel=channel, message_id="reply",
                             content="Synthetic answer", role="assistant")
    with Session(migrated_native_schema) as session, session.begin():
        job = seed_delivered_native_answer(session, owner=source.owner_user_id, channel=channel,
            question_id="question", answer_id="reply", question="Synthetic question", answer=source.content)
        job_id = job.id
    payload = NativeMessageFeedbackUpsert(native_source_revision=1, feedback="dislike", reason_code="inaccurate",
        detail="Synthetic reason", suggested_answer="Synthetic correction")
    def write(session, value):
        return NativeConversationActivityRepository(session).set_feedback(source=source, payload=value,
                                                                          delivered_answers=AnswerReadModel(session))
    with Session(migrated_native_schema) as session, session.begin():
        assert write(session, payload)["native_source_status"] == "applied"
    with Session(migrated_native_schema) as session, session.begin():
        assert write(session, payload)["native_source_status"] == "duplicate"
    with pytest.raises(ConversationActivityConflict), Session(migrated_native_schema) as session, session.begin():
        write(session, payload.model_copy(update={"detail": "Different reason at same revision"}))
    with Session(migrated_native_schema) as session:
        row = session.scalar(select(MessageFeedback).where(MessageFeedback.raven_channel_id == channel))
        assert (row.detail, row.suggested_answer) == ("Synthetic reason", "Synthetic correction")
        assert session.get(RagChatJob, job_id).native_feedback_source_revision == 1
    with Session(migrated_native_schema) as session, session.begin():
        assert write(session, payload.model_copy(update={"native_source_revision": 2, "detail": "Newer reason"}))["native_source_status"] == "applied"
    with Session(migrated_native_schema) as session:
        row = session.scalar(select(MessageFeedback).where(MessageFeedback.raven_channel_id == channel))
        assert row.detail == "Newer reason"
        assert session.get(RagChatJob, job_id).native_feedback_source_revision == 2
