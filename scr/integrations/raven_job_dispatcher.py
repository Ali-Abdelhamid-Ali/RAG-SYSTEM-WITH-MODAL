"""Thin process entrypoint that imports the canonical job-service module once.

It is the composition root of the dispatcher process, so it also hands the
dispatcher its two trace ports (M8.1): the database loader, which reads rows
from four slices, and the LangSmith exporter.  Both are inert unless
``RAG_TRACE_EXPORT_ENABLED=true``.

It also chooses the Raven adapters (WS1): with the default
``RAVEN_INTEGRATION_MODE=legacy_bridge`` it passes nothing and the bridge
clients are built as before; with ``rest`` it passes the REST integration,
whose delivery client (WS2) revalidates the question, then turns the "⏳"
reply into the answer.  The Raven inbox that accepts questions in ``rest``
mode is its own process, ``python -m scr.raven_inbox``.
"""

from __future__ import annotations

import asyncio
from functools import partial
from scr.DB.crud.answer_read_model import AnswerReadModel

from scr.integrations.frappe_rest.composition import raven_integration_from_environment
from scr.integrations.raven_job_service import run_dispatcher_from_environment
from scr.integrations.raven_job_trace_loader import SqlAlchemyJobTraceLoader
from scr.trace_langsmith import langsmith_trace_exporter_factory
from scr.integrations.student_feedback_delivery import running_student_feedback_delivery
from scr.integrations.feedback_job_projection import SQLFeedbackJobProjection


def read_feedback_trace_owner(session,job_id):
    return AnswerReadModel(session).student_feedback_trace_owner(job_id)


def raven_integration_ports() -> dict:
    """No keyword in the default mode, so the legacy bridge path is called as before."""

    integration = raven_integration_from_environment()
    return {} if integration.mode == "legacy_bridge" else {"raven_integration": integration}


if __name__ == "__main__":  # pragma: no cover - supervisor entrypoint
    asyncio.run(
        run_dispatcher_from_environment(
            trace_loader_factory=SqlAlchemyJobTraceLoader,
            trace_exporter_factory=langsmith_trace_exporter_factory,
            feedback_maintenance=partial(running_student_feedback_delivery,owner_reader=read_feedback_trace_owner,
                                         job_projection=SQLFeedbackJobProjection()),
            **raven_integration_ports(),
        )
    )
