"""The read model ``answering`` publishes over ``rag_chat_jobs`` and ``model_runs``.

``analytics`` and ``conversation`` read these tables only through
``scr/DB/crud/answer_read_model.py`` since 2026-10-11 (the user's decision
ق-ل).  The report output it feeds is pinned byte for byte by
``test/scr/integrations/test_analytics_reporting.py::test_report_documents_are_byte_identical_to_the_pre_split_repository``.
"""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from scr.DB.crud.answer_read_model import (
    AnswerReadModel,
    DeliveredAnswer,
    DeliveredAnswerNotFound,
    accepted_answer_questions,
    native_model_runs,
)
from scr.DB.crud.conversation_activity import DeliveredAnswerVerifier
from scr.DB.models import ModelRun, RagChatJob
from scr.DB.schemas.raven_provenance import RavenMessageRef

_OWNER = "synthetic.read.model@example.invalid"
_SITE = "synthetic.test"
_CHANNEL = "thread-read-model"
_WINDOW = (datetime(2026, 3, 1), datetime(2026, 3, 2))


def _ref(message_id: str, owner: str = _OWNER) -> RavenMessageRef:
    return RavenMessageRef(owner_user_id=owner, site=_SITE, channel_id=_CHANNEL, message_id=message_id)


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


def _run(index: int, *, outcome: str = "succeeded", answer_id: str | None = None,
         started: datetime = datetime(2026, 3, 1, 12)) -> ModelRun:
    return ModelRun(
        id=UUID(int=100 + index), chat_id=None, raven_owner_user_id=_OWNER, raven_site=_SITE,
        raven_channel_id=_CHANNEL, raven_triggering_message_id=f"question-{index}", raven_source_revision=1,
        raven_answer_message_id=answer_id, raven_provenance_key=sha256(f"run-{index}".encode()).hexdigest(),
        invocation_kind="answer", outcome=outcome, provider="synthetic-provider",
        configured_model="synthetic-model", started_at=started, latency_ms=5,
    )


def test_the_report_projections_expose_only_their_declared_columns() -> None:
    """No prompt, answer, question or provider request value can reach a report."""

    questions = accepted_answer_questions(start_at=_WINDOW[0], end_at=_WINDOW[1], name="q")
    runs = native_model_runs(start_at=_WINDOW[0], end_at=_WINDOW[1], name="r")
    assert list(questions.c.keys()) == ["owner_user_id", "site", "channel_id"]
    assert list(runs.c.keys()) == [
        "owner_user_id", "site", "channel_id", "outcome", "usage_source",
        "input_tokens", "output_tokens", "total_tokens", "latency_ms",
    ]
    assert (questions.name, runs.name) == ("q", "r")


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
        )
        for answer, content in (
            (_ref("answer-1"), "edited answer"),
            (_ref("answer-1", owner="synthetic.other@example.invalid"), "stored answer"),
            (_ref("answer-2"), "stored answer"),
            (_ref("answer-3"), "stored answer"),
            (_ref("answer-4"), "stored answer"),
            (_ref("answer-5"), "stored answer"),
            (_ref("answer-absent"), "stored answer"),
        ):
            with pytest.raises(DeliveredAnswerNotFound, match="not a verified delivered job"):
                model.require_delivered_answer(answer=answer, content=content)
        session.rollback()


@pytest.mark.non_rag_mariadb
def test_succeeded_answer_run_must_bind_exactly_the_question_and_reply(migrated_native_schema) -> None:
    with Session(migrated_native_schema) as session:
        session.add_all([
            _run(1, answer_id="answer-1"),
            _run(2, outcome="failed", answer_id="answer-2"),
            _run(3),
        ])
        session.flush()
        model = AnswerReadModel(session)
        assert model.is_succeeded_answer_run(
            model_run_id=UUID(int=101), question=_ref("question-1"), answer=_ref("answer-1"),
        )
        for run_id, question, answer in (
            (UUID(int=101), _ref("question-1"), _ref("answer-other")),
            (UUID(int=101), _ref("question-other"), _ref("answer-1")),
            (UUID(int=102), _ref("question-2"), _ref("answer-2")),
            (UUID(int=103), _ref("question-3"), _ref("answer-3")),
            (uuid4(), _ref("question-1"), _ref("answer-1")),
        ):
            assert not model.is_succeeded_answer_run(model_run_id=run_id, question=question, answer=answer)
        session.rollback()


@pytest.mark.non_rag_mariadb
def test_report_projections_count_only_native_answer_jobs_and_runs_inside_the_window(migrated_native_schema) -> None:
    with Session(migrated_native_schema) as session:
        session.add_all([
            _job(1),
            _job(2, state="queued"),
            _job(3, kind="summary"),
            _job(4, accepted=datetime(2026, 3, 2)),  # the end bound is exclusive
            _job(5, accepted=datetime(2026, 3, 1)),  # the start bound is inclusive
            _run(1),
            _run(2, started=datetime(2026, 2, 28, 23, 59, 59)),
            _run(3, outcome="started"),
        ])
        session.flush()
        questions = accepted_answer_questions(start_at=_WINDOW[0], end_at=_WINDOW[1], name="window_questions")
        runs = native_model_runs(start_at=_WINDOW[0], end_at=_WINDOW[1], name="window_runs")
        assert session.scalar(select(func.count()).select_from(questions)) == 3
        assert sorted(session.scalars(select(runs.c.outcome))) == ["started", "succeeded"]
        session.rollback()
