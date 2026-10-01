"""Trusted synchronous analytics adapter for the legacy RAG graph.

The RAG graph runs in FastAPI's worker thread.  This adapter opens a short
transaction for each model-run lifecycle transition and never retains it across
Gateway I/O.  It exists separately from the asynchronous Raven chat recorder
because neither transport may drive the other's lifecycle.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Protocol
from uuid import UUID

from scr.integrations.model_telemetry import ModelInvocation, ModelInvocationFinish
from scr.stores.access.backend_client import StudentAccessContext


LOGGER = logging.getLogger("rag.model_telemetry")


@dataclass(frozen=True)
class TrustedRagModelCall:
    """Parent-verified identity for one persisted RAG source message.

    The caller creates ``run_id`` only for an actual pending model invocation.
    It is never derived from request text and cannot be supplied by an HTTP
    client without the host's access/context adapters.
    """

    owner: StudentAccessContext
    chat_id: UUID
    question_message_id: UUID
    run_id: UUID
    logical_request_id: str | None = None


class RagModelTelemetryAdapter(Protocol):
    """Synchronous short-transaction port used by ``MedMoModalClient``."""

    def start(self, invocation: ModelInvocation) -> bool: ...

    def finish(self, invocation: ModelInvocation, result: ModelInvocationFinish) -> bool: ...


class SQLAlchemyRagModelTelemetryAdapter:
    """Persist only real RAG Gateway calls; no DB transaction spans HTTP."""

    def __init__(self, session_factory: object) -> None:
        self._session_factory = session_factory

    def start(self, invocation: ModelInvocation) -> bool:
        try:
            from scr.DB.crud.analytics import AnalyticsRepository
            from scr.DB.schemas.analytics import ModelRunStart

            with self._session_factory() as session:
                with session.begin():
                    AnalyticsRepository(session).start_model_run(
                        owner=invocation.owner,
                        payload=ModelRunStart(
                            run_id=invocation.run_id,
                            chat_id=invocation.chat_id,
                            invocation_kind=invocation.kind,
                            provider=invocation.provider,
                            configured_model=invocation.configured_model,
                            logical_request_id=invocation.logical_request_id,
                            prompt_version=invocation.prompt_version,
                            triggering_message_id=invocation.triggering_message_id,
                            prompt_messages=(
                                [{"role": item.role, "content": item.content} for item in invocation.prompt_messages]
                                if invocation.prompt_messages is not None
                                else None
                            ),
                            request_parameters=(
                                {
                                    "model": invocation.request_parameters.model,
                                    "max_tokens": invocation.request_parameters.max_tokens,
                                    **(
                                        {"temperature": invocation.request_parameters.temperature}
                                        if invocation.request_parameters.temperature is not None
                                        else {}
                                    ),
                                }
                                if invocation.request_parameters is not None
                                else None
                            ),
                            input_attachment=(
                                {
                                    "present": True,
                                    "content_type": invocation.input_attachment.content_type,
                                    "name": invocation.input_attachment.name,
                                    "byte_count": invocation.input_attachment.byte_count,
                                }
                                if invocation.input_attachment is not None
                                else None
                            ),
                        ),
                    )
            LOGGER.info(
                "rag_model_run_started run_id=%s chat_id=%s source_message_id=%s",
                invocation.run_id,
                invocation.chat_id,
                invocation.triggering_message_id,
            )
            return True
        except Exception as error:
            LOGGER.warning(
                "rag_model_run_start_unavailable run_id=%s error_type=%s",
                invocation.run_id,
                type(error).__name__,
            )
            return False

    def finish(self, invocation: ModelInvocation, result: ModelInvocationFinish) -> bool:
        from scr.DB.schemas.analytics import ModelRunFinish

        payload = ModelRunFinish(
            outcome=result.outcome,
            gateway_request_id=result.gateway_request_id,
            upstream_http_status=result.upstream_http_status,
            failure_kind=result.failure_kind,
            returned_model=result.returned_model,
            latency_ms=result.latency_ms,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
            total_tokens=result.usage.total_tokens,
            cached_tokens=result.usage.cached_tokens,
            usage_source=result.usage.usage_source,
            finish_reason=result.finish_reason,
        )
        for attempt in range(1, 3):
            try:
                from scr.DB.crud.analytics import AnalyticsRepository

                with self._session_factory() as session:
                    with session.begin():
                        AnalyticsRepository(session).finish_model_run(
                            owner=invocation.owner,
                            run_id=invocation.run_id,
                            payload=payload,
                        )
                return True
            except Exception as error:
                if attempt == 2:
                    LOGGER.warning(
                        "rag_model_run_finish_unavailable run_id=%s outcome=%s attempts=%s error_type=%s",
                        invocation.run_id,
                        result.outcome,
                        attempt,
                        type(error).__name__,
                    )
                    return False
                LOGGER.info(
                    "rag_model_run_finish_retry run_id=%s outcome=%s attempt=%s error_type=%s",
                    invocation.run_id,
                    result.outcome,
                    attempt,
                    type(error).__name__,
                )
        return False

    def bind_answer(self, *, owner: StudentAccessContext, run_id: UUID, answer_message_id: UUID) -> bool:
        """Bind only an authoritative host-persisted assistant reply.

        The RAG graph never calls this itself because it does not own message
        persistence. A host integration may call it after its own transaction
        commits the matching assistant message; no adjacent reply is guessed.
        """

        try:
            from scr.DB.crud.analytics import AnalyticsRepository

            with self._session_factory() as session:
                with session.begin():
                    AnalyticsRepository(session).finalize_model_run_answer(
                        owner=owner,
                        run_id=run_id,
                        answer_message_id=answer_message_id,
                    )
            return True
        except Exception as error:
            LOGGER.warning(
                "rag_model_run_answer_bind_unavailable run_id=%s error_type=%s",
                run_id,
                type(error).__name__,
            )
            return False
