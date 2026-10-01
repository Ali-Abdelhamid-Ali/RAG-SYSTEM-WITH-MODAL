"""Capture selected, actually executed Qdrant retrievals without transcript text."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, Protocol
from uuid import UUID, uuid5

from scr.stores.access.backend_client import StudentAccessContext


LOGGER = logging.getLogger("rag.retrieval_telemetry")
_RESULT_NAMESPACE = UUID("f9f31b1b-b441-51ef-ae9c-85e1b2d0262c")


@dataclass(frozen=True)
class RetrievalAnalyticsContext:
    """Trusted ownership supplied by the authenticated controller, never the client."""

    owner: StudentAccessContext
    chat_id: UUID
    retrieval_request_id: UUID
    # This is populated only from a parent-verified, persisted user source.
    # Generic RAG callers leave it unset and do not install this context.
    query_message_id: UUID | None = None
    model_run_id: UUID | None = None


class RetrievalRecorder(Protocol):
    def record_selected(self, context: RetrievalAnalyticsContext, sources: list[dict[str, Any]]) -> bool: ...


class NullRetrievalRecorder:
    def record_selected(self, context: RetrievalAnalyticsContext, sources: list[dict[str, Any]]) -> bool:
        return True


class SQLAlchemyRetrievalRecorder:
    """A synchronous graph hook; it opens one short DB transaction after retrieval."""

    def __init__(self, session_factory: object, *, collection_by_group: dict[str, str]) -> None:
        self._session_factory = session_factory
        self._collection_by_group = dict(collection_by_group)

    def record_selected(self, context: RetrievalAnalyticsContext, sources: list[dict[str, Any]]) -> bool:
        rows = []
        for rank, source in enumerate(sources, start=1):
            group = source.get("source_group") if isinstance(source, dict) else None
            chunk = source.get("id") if isinstance(source, dict) else None
            collection = self._collection_by_group.get(group) if isinstance(group, str) else None
            if not collection or not isinstance(chunk, (str, int)):
                continue
            chunk_id = str(chunk)
            if not chunk_id or len(chunk_id) > 255:
                continue
            document_id = source.get("resource_id") or source.get("file_id")
            if document_id is not None:
                document_id = str(document_id)
                if len(document_id) > 255:
                    document_id = None
            result_id = uuid5(_RESULT_NAMESPACE, f"{context.retrieval_request_id}:{rank}:{chunk_id}")
            rows.append((result_id, collection, chunk_id, rank, document_id, source))
        if not rows:
            return True
        try:
            from scr.DB.crud.analytics import AnalyticsRepository
            from scr.DB.schemas.analytics import RetrievalResultCreate

            with self._session_factory() as session:
                with session.begin():
                    AnalyticsRepository(session).record_retrieval_results(
                        owner=context.owner,
                        chat_id=context.chat_id,
                        retrieval_request_id=context.retrieval_request_id,
                        model_run_id=context.model_run_id,
                        results=tuple(
                            RetrievalResultCreate(
                                result_id=result_id,
                                provider="qdrant",
                                collection_name=collection,
                                chunk_id=chunk_id,
                                selected_rank=rank,
                                document_id=document_id,
                                query_message_id=context.query_message_id,
                                vector_score=_score(source.get("vector_score")),
                                reranker_score=_score(source.get("reranker_score")),
                            )
                            for result_id, collection, chunk_id, rank, document_id, source in rows
                        ),
                    )
        except Exception as error:
            # Retrieval already happened.  Keep generation available while
            # emitting only correlation-free operational metadata.
            LOGGER.warning("retrieval_analytics_unavailable error_type=%s selected=%s", type(error).__name__, len(rows))
            return False
        return True


def _score(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if value == value and value not in {float("inf"), float("-inf")} else None
