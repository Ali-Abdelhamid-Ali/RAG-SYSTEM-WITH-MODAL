"""Owner-scoped Raven job status and active-memory operations for the S2S bridge."""

from __future__ import annotations

from datetime import UTC, datetime
from math import exp, isfinite
from typing import Any

import anyio

# Same slice (``answering``): the durable citation read side.  A module
# import, so a test can replace ``NativeAnswerEvidenceRepository`` on it.
import scr.DB.crud.native_answer_evidence as native_answer_evidence
from scr.stores.access import StudentAccessContext
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.DB.validation import VALID_ANSWER_OUTCOMES


class RavenMetadataService:
    def __init__(self, *, session_factory: Any, adapter: Any) -> None:
        self._session_factory = session_factory
        self._adapter = adapter

    async def job_status(
        self, *, owner_user_id: str, channel_id: str, question_message_id: str, source_revision: int = 0
    ) -> dict[str, object]:
        """Return safe state only for the bridge-verified source event."""

        access = _access(owner_user_id)

        def read() -> dict[str, object]:
            from scr.DB.crud.jobs import RagChatJobWorkerStore

            status = RagChatJobWorkerStore(self._session_factory).get_owned_answer_job(
                access=access,
                site=self._adapter.site,
                channel_id=channel_id.strip(),
                question_message_id=question_message_id.strip(),
                source_revision=source_revision,
            )
            if status is None:
                raise PermissionError("job is not accessible")
            state = _public_job_state(status.state, status.failure_kind)
            return {
                "job_id": str(status.id),
                "status": state,
                "updated_at": _utc_rfc3339(status.updated_at),
                "terminal": _public_terminal_answer_metadata(getattr(status, "answer_decision", None)),
            }

        return await anyio.to_thread.run_sync(read)

    async def cancel_uncertain_job(
        self, *, owner_user_id: str, channel_id: str, question_message_id: str, source_revision: int = 0
    ) -> bool:
        """Acknowledge an uncertain answer without reissuing model generation."""

        access = _access(owner_user_id)

        def cancel() -> bool:
            from scr.DB.crud.jobs import RagChatJobWorkerStore

            return RagChatJobWorkerStore(self._session_factory).cancel_uncertain_answer(
                access=access,
                site=self._adapter.site,
                channel_id=channel_id.strip(),
                question_message_id=question_message_id.strip(),
                source_revision=source_revision,
            )

        return await anyio.to_thread.run_sync(cancel)

    async def library_citations(self, *, question) -> list[dict[str, object]]:
        """Return only durable, display-safe citations for one verified source revision."""

        def read() -> list[dict[str, object]]:
            with self._session_factory() as session:
                citations = native_answer_evidence.NativeAnswerEvidenceRepository(
                    session
                ).list_delivered_native_library_citations(question=question)
            return [_citation_response(citation) for citation in citations]

        return await anyio.to_thread.run_sync(read)

    async def library_citations_for_reply(
        self, *, owner_user_id: str, channel_id: str, reply_message_id: str
    ) -> dict[str, object]:
        """Return display-safe citations or an exact durable receipt state."""

        answer = RavenMessageRef(
            owner_user_id=owner_user_id.strip(),
            site=self._adapter.site,
            channel_id=channel_id.strip(),
            message_id=reply_message_id.strip(),
        )

        def read() -> dict[str, object]:
            with self._session_factory() as session:
                repository = native_answer_evidence.NativeAnswerEvidenceRepository(session)
                state = repository.native_library_citation_state_for_reply(answer=answer)
                citations = (
                    repository.list_delivered_native_library_citations_for_reply(answer=answer)
                    if state == "available"
                    else ()
                )
            return {
                "state": state,
                "citations": [_citation_response(citation) for citation in citations],
            }

        return await anyio.to_thread.run_sync(read)

    async def library_relevance_for_reply(
        self, *, owner_user_id: str, channel_id: str, reply_message_id: str
    ) -> dict[str, object]:
        """Return label-only reranker metadata for one authenticated reply."""

        result = await self.library_citations_for_reply(
            owner_user_id=owner_user_id, channel_id=channel_id, reply_message_id=reply_message_id,
        )
        # The citation projection intentionally does not serialize this raw
        # score. It remains available here only as paired, label-only metadata
        # after the same durable owner/reply check.
        answer = RavenMessageRef(
            owner_user_id=owner_user_id.strip(), site=self._adapter.site,
            channel_id=channel_id.strip(), message_id=reply_message_id.strip(),
        )

        def read() -> list[dict[str, object]]:
            with self._session_factory() as session:
                citations = native_answer_evidence.NativeAnswerEvidenceRepository(
                    session
                ).list_delivered_native_library_citations_for_reply(answer=answer)
            return [_relevance_response(citation) for citation in citations]

        if result["state"] != "available":
            return {"state": result["state"], "sources": []}
        return {"state": "available", "sources": await anyio.to_thread.run_sync(read)}

    async def terminal_answer_for_reply(
        self, *, owner_user_id: str, channel_id: str, reply_message_id: str
    ) -> dict[str, object]:
        """Read only an exact reply's fenced terminal decision projection."""

        access = _access(owner_user_id)

        def read() -> dict[str, object]:
            from scr.DB.crud.jobs import RagChatJobWorkerStore

            status = RagChatJobWorkerStore(self._session_factory).get_owned_native_answer_decision_for_reply(
                access=access,
                site=self._adapter.site,
                channel_id=channel_id.strip(),
                raven_reply_message_id=reply_message_id.strip(),
            )
            if status.state not in {"pending", "available", "none"}:
                raise RuntimeError("native terminal state is invalid")
            return {
                "state": status.state,
                "terminal": _public_terminal_answer_metadata(status.answer_decision),
            }

        return await anyio.to_thread.run_sync(read)


def _citation_response(citation) -> dict[str, object]:
    """Expose pages only for a true multi-page citation; old clients stay valid."""

    result: dict[str, object] = {
        "label": citation.label,
        "title": citation.title,
        "page_number_zero_based": citation.page_number_zero_based,
        "rank": citation.rank,
        "scope": citation.scope,
    }
    pages = getattr(citation, "page_numbers_zero_based", None)
    if pages is not None:
        result["page_numbers_zero_based"] = list(pages)
    return result


def _relevance_response(citation) -> dict[str, object]:
    raw = getattr(citation, "reranker_score", None)
    result: dict[str, object] = {"label": citation.label}
    if raw is not None:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not isfinite(float(raw)):
            raise RuntimeError("stored reranker score is invalid")
        score = float(raw)
        relevance = 1.0 / (1.0 + exp(-score)) if score >= 0 else exp(score) / (1.0 + exp(score))
        result.update({
            "reranker_score": score,
            "reranker_relevance": relevance,
            "reranker_relevance_transform": "sigmoid-v1",
        })
    return result


def _public_terminal_answer_metadata(decision: object) -> dict[str, str | None] | None:
    """Project the fenced answer decision to the tiny bridge/UI contract."""

    if decision is None:
        return None
    outcome = getattr(decision, "outcome", None)
    finish_reason = getattr(decision, "finish_reason", None)
    fallback_status = getattr(decision, "fallback_status", None)
    # The one declared vocabulary, never a typed copy (M5.3).
    if outcome not in VALID_ANSWER_OUTCOMES:
        return None
    if fallback_status not in {"none", "reranker_fallback", "rewrite_fallback", "no_context", "clarification"}:
        return None
    if outcome in {"no_context", "clarification"}:
        if finish_reason is not None or fallback_status != outcome:
            return None
    elif outcome == "outside_sources":
        # M5.3: published as is.  The bridge, not this API, projects it for
        # the frozen Raven UI, which knows only the three earlier outcomes.
        if (
            finish_reason not in {"stop", "length", "content_filter", "unknown"}
            or fallback_status == "clarification"
            or getattr(decision, "observation_kind", None) is not None
        ):
            return None
    elif finish_reason not in {"stop", "length", "content_filter", "unknown"} or fallback_status in {"no_context", "clarification"}:
        return None
    result: dict[str, str | None] = {
        "outcome": outcome,
        "finish_reason": finish_reason,
        "fallback_status": fallback_status,
    }
    observation_kind = getattr(decision, "observation_kind", None)
    if observation_kind is not None:
        if (
            observation_kind != "visual_observation"
            or outcome != "model"
            or finish_reason not in {"stop", "length", "content_filter", "unknown"}
            or fallback_status in {"no_context", "clarification"}
        ):
            return None
        result["observation_kind"] = observation_kind
    return result



def _access(owner_user_id: str) -> StudentAccessContext:
    return StudentAccessContext(user_id=owner_user_id.strip(), role="student", course_offering_ids=())


def _utc_rfc3339(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _public_job_state(state: str, failure_kind: str | None) -> str:
    if state == "pending":
        return "queued"
    if state == "processing":
        return "dispatching"
    if state == "generating":
        return "generating"
    if state == "answered" or state == "delivering":
        return "delivering"
    if state == "delivered":
        return "delivered"
    if state == "uncertain":
        return "uncertain"
    if state == "failed" and failure_kind == "stale_source":
        return "stale"
    if state == "failed" and failure_kind == "cancelled":
        return "cancelled"
    return "failed"
