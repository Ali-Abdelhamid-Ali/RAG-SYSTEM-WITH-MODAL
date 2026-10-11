"""Synthetic native rows shared by the native writer tests in this directory.

Moved from ``test_native_analytics.py`` on 2026-10-11, when its writers were
split between ``conversation``, ``answering`` and ``analytics`` (ق-ل).
"""
from __future__ import annotations

from uuid import uuid4


def verified_source(*, owner: str, channel: str, message_id: str, content: str, role: str):
    """Synthetic resolver output; the tested repository never accepts browser fields."""
    from datetime import UTC, datetime
    from hashlib import sha256

    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime.now(UTC)
    return VerifiedRavenSource(
        owner_user_id=owner,
        assigned_bot_id="synthetic-assistant-bot",
        site="synthetic.test",
        conversation_channel_id=channel,
        message_channel_id=channel,
        source_title=None,
        channel_created_at=now,
        channel_last_activity_at=now,
        last_activity_is_creation_fallback=False,
        message_id=message_id,
        content=content,
        message_created_at=now,
        role=role,  # type: ignore[arg-type]
        source_key=sha256(f"{channel}:{message_id}".encode()).hexdigest(),
        source_revision=1,
    )


def seed_delivered_native_answer(session, *, owner: str, channel: str, question_id: str, answer_id: str, question: str, answer: str):
    """Seed only the delivered-answer prerequisite for feedback/training writers."""
    from datetime import UTC, datetime
    from hashlib import sha256

    from scr.DB.models import RagChatJob

    job = RagChatJob(
        id=uuid4(),
        job_key=uuid4().hex * 2,
        kind="answer",
        owner_user_id=owner,
        site="synthetic.test",
        channel_id=channel,
        question_message_id=question_id,
        source_revision=1,
        question=question,
        question_digest=sha256(question.encode()).hexdigest(),
        raven_reply_message_id=answer_id,
        answer_content=answer,
        answer_content_digest=sha256(answer.encode()).hexdigest(),
        state="delivered",
        completed_at=datetime.now(UTC),
    )
    session.add(job)
    session.flush()
    return job
