"""The database reader behind one answered question's trace (M8.1, 2026-10-12).

Why this lives in the composition root
--------------------------------------
A trace of one answer joins rows that four slices own: the job
(``answering``), its retrieval results (``retrieval``), the source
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
* ``retrieval_results`` of the job's exact question revision (same owner,
  site, channel, question message and source revision): rank,
  dense/sparse/RRF/rerank scores, page(s), scope and ``cited``;
* ``rag_library_versions.extraction_manifest`` for the exact text of each
  cited-or-not chunk (the manifest keeps every chunk's text; the chunk is
  found by recomputing its deterministic Qdrant point id), plus the version's
  file name and the resource title -- only when the trace mode is ``full``.
  Since M13 T18 that text is the kept (seed) chunk only: the model saw it
  merged with the chunk before and after it under the same label, and those
  neighbour indexes are not persisted, so the span is seed-only by design and
  its ``pages`` (the stored merged range) can be wider than its text;
* ``message_feedback`` for the delivered reply, when the student rated it.

Tracing coverage (2026-11-01): the request channel is derived from the
stored ``channel_id`` (``mobile:`` ids are the mobile app), and each evidence
row carries its point id (``chunk_id``) so the trace can link it to its
search/rerank candidate captured in process.

What it no longer reads (M8.2, 2026-10-12)
------------------------------------------
``model_runs`` was dropped by the owner's decision ("نشيل جداول التسجيل البحت
بس").  The rewrite and answer runs -- prompt messages, request parameters,
tokens, latency, model, finish reason -- are captured in process at the call
(``scr/integrations/model_telemetry.TraceModelRunRecorder``) and merged into
the record by the sink's fact buffer, so this loader returns no model runs.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
import json
from typing import Any
from uuid import UUID

from sqlalchemy import select

from scr.DB.models.message_feedback import MessageFeedback
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.schemas.native_library import NativeAnswerDecision
from scr.shared.mobile_channel import is_mobile_channel
from scr.stores.library.pipeline import deterministic_point_id
from scr.trace_export import EvidenceFact, FeedbackFact, JobTraceRecord

#: A manifest larger than this is not parsed for trace text (the chunk keeps
#: its scores and provenance; its text origin reads ``unavailable``).
_MAX_MANIFEST_CHARACTERS = 64 * 1024 * 1024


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
            rows = list(session.scalars(
                select(RetrievalResult)
                .where(
                    RetrievalResult.chat_id.is_(None),
                    RetrievalResult.raven_owner_user_id == job.owner_user_id,
                    RetrievalResult.raven_site == job.site,
                    RetrievalResult.raven_channel_id == job.channel_id,
                    RetrievalResult.raven_query_message_id == job.question_message_id,
                    RetrievalResult.raven_source_revision == job.source_revision,
                )
                .order_by(RetrievalResult.recorded_at, RetrievalResult.retrieval_request_id, RetrievalResult.selected_rank)
            )) if job.kind == "answer" else []
            texts = self._chunk_texts(session, rows) if self._include_text else {}
            titles = self._source_names(session, rows) if self._include_text else {}
            feedback = self._feedback(session, job)
            decision = _decision(job.answer_decision_json)
            return JobTraceRecord(
                job_id=job.id,
                kind=job.kind,
                state=job.state,
                owner_user_id=job.owner_user_id,
                identity_epoch=job.owner_identity_epoch,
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
                response_kind=decision.response_kind if decision is not None else None,
                service_grounding_outcome=decision.service_grounding_outcome if decision is not None else None,
                regeneration_reason=decision.regeneration_reason if decision is not None else None,
                answer_incomplete=decision.answer_incomplete if decision is not None else None,
                citation_support_status=decision.citation_support_status if decision is not None else None,
                citation_supported_count=decision.citation_supported_count if decision is not None else None,
                citation_low_support_count=decision.citation_low_support_count if decision is not None else None,
                pivot_status=decision.pivot_status if decision is not None else None,
                valid_citation_count=decision.valid_citation_count if decision is not None else None,
                unknown_citation_count=decision.unknown_citation_count if decision is not None else None,
                source_count=decision.source_count if decision is not None else None,
                cited_sentence_count=decision.cited_sentence_count if decision is not None else None,
                answer_sentence_count=decision.answer_sentence_count if decision is not None else None,
                query_rewrite_status=decision.query_status if decision is not None else None,
                question_text=job.question if self._include_text else None,
                answer_text=job.answer_content if self._include_text else None,
                evidence=tuple(_evidence_fact(row, texts, titles) for row in rows),
                feedback=feedback,
                # Tracing coverage (2026-11-01): the channel is in the stored
                # channel id (every mobile id starts ``mobile:``).
                request_channel="mobile" if is_mobile_channel(job.channel_id) else "raven",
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


def _evidence_fact(
    row: RetrievalResult,
    texts: dict[tuple[str, str], tuple[int, str]],
    titles: dict[UUID, tuple[str | None, str | None]],
) -> EvidenceFact:
    located = texts.get((row.collection_name, row.chunk_id))
    title, source_name = titles.get(row.rag_library_version_id, (None, None)) if row.rag_library_version_id else (None, None)
    return EvidenceFact(
        model_run_id=None,
        retrieval_request_id=row.retrieval_request_id,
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
        point_id=_point_uuid(row.chunk_id),
    )


def _point_uuid(value: object) -> UUID | None:
    """``retrieval_results.chunk_id`` is the Qdrant point id as text."""

    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


__all__ = ["SqlAlchemyJobTraceLoader"]
