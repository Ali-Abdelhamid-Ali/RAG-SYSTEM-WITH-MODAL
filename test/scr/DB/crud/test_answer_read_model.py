"""The read model ``answering`` publishes over ``rag_chat_jobs``.

``conversation`` (feedback) proves a reply is a delivered answer only through
``scr/DB/crud/answer_read_model.py`` (the user's decision ق-ل, 2026-10-11).
Since M8.2 (2026-10-12) the proof reads ``rag_chat_jobs`` alone: the report
projections and the ``model_runs`` check left with that table.
"""
from __future__ import annotations

import ast
from hashlib import sha256
from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy.orm import Session

import scr.DB.crud.answer_read_model as answer_read_model
from scr.DB.crud.answer_read_model import (
    AnswerReadModel,
    DeliveredAnswer,
    DeliveredAnswerNotFound,
)
from scr.DB.crud.conversation_activity import DeliveredAnswerVerifier
from scr.DB.models import RagChatJob
from scr.DB.schemas.raven_provenance import RavenMessageRef

_OWNER = "synthetic.read.model@example.invalid"
_SITE = "synthetic.test"
_CHANNEL = "thread-read-model"


def _ref(message_id: str, owner: str = _OWNER, *, site: str = _SITE, channel: str = _CHANNEL) -> RavenMessageRef:
    return RavenMessageRef(owner_user_id=owner, site=site, channel_id=channel, message_id=message_id)


def _job(index: int, *, state: str = "delivered", kind: str = "answer", answer: str | None = "stored answer",
         digest: str | None = None, accepted: datetime = datetime(2026, 3, 1, 12)) -> RagChatJob:
    question = f"question {index}"
    return RagChatJob(
        id=UUID(int=index), job_key=sha256(f"read-model-{index}".encode()).hexdigest(), kind=kind,
        owner_user_id=_OWNER, site=_SITE, channel_id=_CHANNEL, question_message_id=f"question-{index}",
        source_revision=1, question=question, question_digest=sha256(question.encode()).hexdigest(),
        raven_reply_message_id=f"answer-{index}", answer_content=answer,
        answer_content_digest=digest if digest is not None else (
            sha256(answer.encode()).hexdigest() if answer is not None else None
        ),
        state=state, accepted_at=accepted, available_at=accepted, updated_at=accepted,
    )


def test_answer_read_model_satisfies_the_conversation_port() -> None:
    """``conversation`` declares the port; ``answering`` satisfies it without importing it."""

    port_signature = DeliveredAnswerVerifier.require_delivered_answer.__annotations__
    implementation = AnswerReadModel.require_delivered_answer.__annotations__
    assert {key: port_signature[key] for key in ("answer", "content")} == {
        key: implementation[key] for key in ("answer", "content")
    }


@pytest.mark.non_rag_mariadb
def test_delivered_answer_is_verified_against_state_kind_owner_text_and_digest(migrated_native_schema) -> None:
    with Session(migrated_native_schema) as session:
        session.add_all([
            _job(1),
            _job(2, state="answered"),
            _job(3, kind="title"),
            _job(4, digest="0" * 64),
            _job(5, answer=None),
        ])
        session.flush()
        model = AnswerReadModel(session)
        assert model.require_delivered_answer(answer=_ref("answer-1"), content="stored answer") == DeliveredAnswer(
            question_message_id="question-1",
            question_digest=sha256(b"question 1").hexdigest(),
            question="question 1",
            job_id=UUID(int=1),
            accepted_at=datetime(2026, 3, 1, 12),
        )
        for answer, content in (
            (_ref("answer-1"), "edited answer"),
            (_ref("answer-1", owner="synthetic.other@example.invalid"), "stored answer"),
            (_ref("answer-2"), "stored answer"),
            (_ref("answer-3"), "stored answer"),
            (_ref("answer-4"), "stored answer"),
            (_ref("answer-5"), "stored answer"),
            (_ref("answer-absent"), "stored answer"),
            (_ref("answer-1", site="other.test"), "stored answer"),
            (_ref("answer-1", channel="thread-other"), "stored answer"),
        ):
            with pytest.raises(DeliveredAnswerNotFound, match="not a verified delivered job"):
                model.require_delivered_answer(answer=answer, content=content)
        session.rollback()


def test_the_read_model_reads_only_rag_chat_jobs() -> None:
    """No import of a dropped trace model can come back unnoticed (M8.2)."""

    tree = ast.parse(Path(answer_read_model.__file__).read_text(encoding="utf-8"))
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    }
    assert imported == {
        "__future__", "dataclasses", "datetime", "uuid", "hashlib", "sqlalchemy", "sqlalchemy.orm",
        "scr.DB.models.rag_chat_job", "scr.DB.schemas.raven_provenance",
    }
    assert set(answer_read_model.__all__) == {"AnswerReadModel", "DeliveredAnswer", "DeliveredAnswerNotFound"}
