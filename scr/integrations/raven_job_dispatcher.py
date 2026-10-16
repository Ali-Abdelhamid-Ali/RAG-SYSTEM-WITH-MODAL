"""Thin process entrypoint that imports the canonical job-service module once.

It is the composition root of the dispatcher process, so it also hands the
dispatcher its two trace ports (M8.1): the database loader, which reads rows
from four slices, and the LangSmith exporter.  Both are inert unless
``RAG_TRACE_EXPORT_ENABLED=true``.
"""

from __future__ import annotations

import asyncio
from functools import partial
from scr.DB.crud.answer_read_model import AnswerReadModel

from scr.integrations.raven_job_service import run_dispatcher_from_environment
from scr.integrations.raven_job_trace_loader import SqlAlchemyJobTraceLoader
from scr.trace_langsmith import langsmith_trace_exporter_factory
from scr.integrations.student_feedback_delivery import running_student_feedback_delivery


def read_feedback_trace_owner(session,job_id):
    return AnswerReadModel(session).student_feedback_trace_owner(job_id)


if __name__ == "__main__":  # pragma: no cover - supervisor entrypoint
    asyncio.run(
        run_dispatcher_from_environment(
            trace_loader_factory=SqlAlchemyJobTraceLoader,
            trace_exporter_factory=langsmith_trace_exporter_factory,
            feedback_maintenance=partial(running_student_feedback_delivery,owner_reader=read_feedback_trace_owner),
        )
    )
