"""The database reader behind one answered question's trace (M8.1, 2026-10-12).

Why this lives in the composition root
--------------------------------------
A trace of one answer joins rows that four slices own: the job and its model
runs (``answering``), its retrieval results (``retrieval``), the source
chunks and titles (``library``) and the student's rating (``conversation``).
No business slice may read all four without a new cross-slice edge, so this
read adapter sits beside the other wiring -- like the conversation-state
adapter in ``scr/integrations/raven_chat_app.py`` -- and is handed to the
dispatcher by ``scr/integrations/raven_job_dispatcher.py``.  It owns no
behaviour beyond the read: it writes nothing, locks nothing, and is called
only on the trace sink's background thread after the delivery receipt commits.

What it reads
-------------
* ``rag_chat_jobs``: question, answer, state, timestamps, attempts, failure,
  and ``answer_decision_json`` (outcome, citation counts, query status);
* ``model_runs`` whose ``logical_request_id`` is the job id: the rewrite and
  the answer, with prompt messages, tokens, latency, model, finish reason;
* ``retrieval_results`` of those runs: rank, dense/sparse/RRF/rerank scores,
  page(s), scope and ``cited``;
* ``rag_library_versions.extraction_manifest`` for the exact text of each
  cited-or-not chunk (the manifest keeps every chunk's text; the chunk is
  found by recomputing its deterministic Qdrant point id), plus the version's
  file name and the resource title -- only when the trace mode is ``full``;
* ``message_feedback`` for the delivered reply, when the student rated it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
import json
from typing import Any
from uuid import UUID

from sqlalchemy import select

from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.model_run import ModelRun
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.schemas.native_library import NativeAnswerDecision
from scr.stores.library.pipeline import deterministic_point_id
from scr.trace_export import EvidenceFact, FeedbackFact, JobTraceRecord, ModelRunFact

#: A manifest larger than this is not parsed for trace text (the chunk keeps
#: its scores and provenance; its text origin reads ``unavailable``).
_MAX_MANIFEST_CHARACTERS = 64 * 1024 * 1024
_MAX_PROMPT_MESSAGES = 64


class SqlAlchemyJobTraceLoader:
    """Read one delivered job's recorded facts.  Read-only; never raises a write."""

    def __init__(self, session_factory: Callable[[], Any], *, include_text: bool = True) -> None:
        self._session_factory = session_factory
        self._include_text = include_text is True

    def __repr__(self) -> str:
        return f"SqlAlchemyJobTraceLoader(include_text={self._include_text!r})"

    def load_job_trace(self, job_id: UUID) -> JobTraceRecord | None:
        with self._session_factory() as session:
            job = session.get(RagChatJob, job_id)
            if job is None:
                return None
            runs = list(session.scalars(
                select(ModelRun)
                .where(ModelRun.logical_request_id == str(job.id))
                .order_by(ModelRun.started_at, ModelRun.id)
            ))
            run_ids = [run.id for run in runs]
            rows = list(session.scalars(
                select(RetrievalResult)
                .where(RetrievalResult.model_run_id.in_(run_ids))
                .order_by(RetrievalResult.model_run_id, RetrievalResult.selected_rank)
            )) if run_ids else []
            texts = self._chunk_texts(session, rows) if self._include_text else {}
            titles = self._source_names(session, rows) if self._include_text else {}
            feedback = self._feedback(session, job)
            decision = _decision(job.answer_decision_json)
            return JobTraceRecord(
                job_id=job.id,
                kind=job.kind,
                state=job.state,
                owner_user_id=job.owner_user_id,
                site=job.site,
                channel_id=job.channel_id,
                question_message_id=job.question_message_id,
                source_revision=job.source_revision,
                traceparent=job.traceparent,
                accepted_at=_utc(job.accepted_at),
                first_pre_dispatch_at=_utc(job.first_pre_dispatch_at),
                generation_started_at=_utc(job.generation_started_at),
                completed_at=_utc(job.completed_at),
                attempts=job.attempts,
                failure_kind=job.failure_kind,
                answer_outcome=decision.outcome if decision is not None else job.answer_reason,
                citation_status=decision.citation_status if decision is not None else None,
                valid_citation_count=decision.valid_citation_count if decision is not None else None,
                unknown_citation_count=decision.unknown_citation_count if decision is not None else None,
                source_count=decision.source_count if decision is not None else None,
                cited_sentence_count=decision.cited_sentence_count if decision is not None else None,
                answer_sentence_count=decision.answer_sentence_count if decision is not None else None,
                query_rewrite_status=decision.query_status if decision is not None else None,
                question_text=job.question if self._include_text else None,
                answer_text=job.answer_content if self._include_text else None,
                model_runs=tuple(_run_fact(run, include_text=self._include_text) for run in runs),
                evidence=tuple(_evidence_fact(row, texts, titles) for row in rows),
                feedback=feedback,
            )

    # -- library text -------------------------------------------------------

    def _chunk_texts(self, session: Any, rows: Iterable[RetrievalResult]) -> dict[tuple[str, str], tuple[int, str]]:
        """``(collection, point id) -> (chunk index, exact chunk text)``."""

        wanted: dict[UUID, set[tuple[str, str]]] = {}
        for row in rows:
            if row.rag_library_version_id is not None and row.chunk_id:
                wanted.setdefault(row.rag_library_version_id, set()).add((row.collection_name, row.chunk_id))
        result: dict[tuple[str, str], tuple[int, str]] = {}
        for version_id, points in wanted.items():
            manifest = session.scalar(
                select(RagLibraryVersion.extraction_manifest).where(RagLibraryVersion.id == version_id)
            )
            for index, text in _manifest_chunks(manifest):
                for collection_name, point_id in points:
                    if str(deterministic_point_id(
                        collection_name=collection_name, version_id=version_id, chunk_index=index,
                    )) == point_id:
                        result[(collection_name, point_id)] = (index, text)
        return result

    def _source_names(self, session: Any, rows: Iterable[RetrievalResult]) -> dict[UUID, tuple[str | None, str | None]]:
        """``version id -> (resource title, version file name)``."""

        version_ids = {row.rag_library_version_id for row in rows if row.rag_library_version_id is not None}
        if not version_ids:
            return {}
        found = session.execute(
            select(RagLibraryVersion.id, RagLibraryResource.title, RagLibraryVersion.source_name)
            .join(RagLibraryResource, RagLibraryResource.id == RagLibraryVersion.resource_id)
            .where(RagLibraryVersion.id.in_(version_ids))
        )
        return {version_id: (title, source_name) for version_id, title, source_name in found}

    @staticmethod
    def _feedback(session: Any, job: RagChatJob) -> FeedbackFact | None:
        if job.raven_reply_message_id is None:
            return None
        row = session.scalar(
            select(MessageFeedback).where(
                MessageFeedback.raven_owner_user_id == job.owner_user_id,
                MessageFeedback.raven_site == job.site,
                MessageFeedback.raven_channel_id == job.channel_id,
                MessageFeedback.raven_message_id == job.raven_reply_message_id,
            )
        )
        if row is None:
            return None
        return FeedbackFact(feedback=row.feedback, updated_at=_utc(row.updated_at))


def _utc(value: datetime | None) -> datetime | None:
    """MariaDB ``DATETIME(6)`` comes back naive; every stored time is UTC."""

    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _decision(value: str | None) -> NativeAnswerDecision | None:
    if value is None:
        return None
    try:
        return NativeAnswerDecision.from_canonical_json(value)
    except (TypeError, ValueError):
        return None


def _manifest_chunks(manifest: object) -> list[tuple[int, str]]:
    if not isinstance(manifest, str) or len(manifest) > _MAX_MANIFEST_CHARACTERS:
        return []
    try:
        payload = json.loads(manifest)
    except ValueError:
        return []
    chunks = payload.get("chunks") if isinstance(payload, dict) else None
    if not isinstance(chunks, list):
        return []
    result: list[tuple[int, str]] = []
    for item in chunks:
        if not isinstance(item, dict):
            continue
        index, text = item.get("index"), item.get("text")
        if isinstance(index, int) and not isinstance(index, bool) and index >= 0 and isinstance(text, str):
            result.append((index, text))
    return result


def _pages(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, str):
        return None
    try:
        pages = json.loads(value)
    except ValueError:
        return None
    if not isinstance(pages, list) or not all(isinstance(page, int) and not isinstance(page, bool) for page in pages):
        return None
    return tuple(pages)


def _messages(value: object) -> tuple[dict[str, str], ...] | None:
    if not isinstance(value, list):
        return None
    result = []
    for item in value[:_MAX_PROMPT_MESSAGES]:
        if isinstance(item, dict) and isinstance(item.get("role"), str) and isinstance(item.get("content"), str):
            result.append({"role": item["role"], "content": item["content"]})
    return tuple(result)


def _run_fact(run: ModelRun, *, include_text: bool) -> ModelRunFact:
    return ModelRunFact(
        run_id=run.id,
        invocation_kind=run.invocation_kind,
        outcome=run.outcome,
        provider=run.provider,
        configured_model=run.configured_model,
        returned_model=run.returned_model,
        prompt_version=run.prompt_version,
        started_at=_utc(run.started_at),
        completed_at=_utc(run.completed_at),
        latency_ms=run.latency_ms,
        input_tokens=run.input_tokens,
        output_tokens=run.output_tokens,
        total_tokens=run.total_tokens,
        cached_tokens=run.cached_tokens,
        finish_reason=run.finish_reason,
        failure_kind=run.failure_kind,
        upstream_http_status=run.upstream_http_status,
        usage_source=run.usage_source,
        prompt_messages=_messages(run.prompt_messages) if include_text else None,
    )


def _evidence_fact(
    row: RetrievalResult,
    texts: dict[tuple[str, str], tuple[int, str]],
    titles: dict[UUID, tuple[str | None, str | None]],
) -> EvidenceFact:
    located = texts.get((row.collection_name, row.chunk_id))
    title, source_name = titles.get(row.rag_library_version_id, (None, None)) if row.rag_library_version_id else (None, None)
    return EvidenceFact(
        model_run_id=row.model_run_id,
        selected_rank=row.selected_rank,
        resource_id=row.rag_library_resource_id,
        version_id=row.rag_library_version_id,
        page=row.rag_library_page,
        pages=_pages(row.rag_library_pages_json),
        library_scope=row.rag_library_scope,
        vector_score=row.vector_score,
        sparse_score=row.sparse_score,
        fused_rank_score=row.fused_rank_score,
        reranker_score=row.reranker_score,
        score_basis=row.score_basis,
        recorded_at=_utc(row.recorded_at),
        cited=row.cited,
        chunk_index=located[0] if located is not None else None,
        chunk_text=located[1] if located is not None else None,
        text_origin="extraction_manifest" if located is not None else "unavailable",
        source_title=title,
        source_name=source_name,
    )


__all__ = ["SqlAlchemyJobTraceLoader"]
