"""Durable retrieval provenance and display-safe citations of native answers.

The ``answering`` slice records which library chunks one generation attempt
of an answer used (``retrieval_results``) and serves the citations of a
delivered reply.  Both read the answer's own job (``rag_chat_jobs``).  They
lived on ``NativeAnalyticsRepository`` until 2026-10-11 (the user's decision
ق-ل).  Since M8.2 (2026-10-12) there is no ``model_runs`` row to prove the
attempt against: the table and ``retrieval_results.model_run_id`` were
dropped, so the write is fenced by the generating job and its lease alone,
and the attempt's in-process run id only keys the deterministic row ids.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from math import isfinite
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryResource
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.schemas.raven_provenance import RavenConversationRef, RavenMessageRef
from scr.DB.validation import validate_access_user_id
from scr.integrations.raven_native_source import VerifiedRavenSource
from scr.stores.library.source_spans import normalize_chunk_page_metadata

from .raven_provenance import canonical_raven_provenance_key
from .jobs import RagChatJobRepository

__all__ = [
    "NativeAnswerEvidenceConflict",
    "NativeAnswerEvidenceNotFound",
    "NativeAnswerEvidenceRepository",
    "NativeLibraryCitation",
]


class NativeAnswerEvidenceNotFound(PermissionError):
    """A verified native source has no eligible durable answer record."""


class NativeAnswerEvidenceConflict(ValueError):
    """Native retrieval or citation provenance conflicts or is invalid."""


_DENSE_COLLECTIONS = {
    "public": "university_materials",
    "private": "student_materials",
}

_HYBRID_COLLECTIONS = {
    "public": "university_materials_hybrid_v1",
    "private": "student_materials_hybrid_v1",
}

_DENSE_SCORE_BASIS = "raw_dense_cosine"

_HYBRID_SCORE_BASIS = "rrf-v1"
#: The BGE-M3 weighted dense+sparse sum (2026-11-05): positive, not bounded by 1.
_HYBRID_WEIGHTED_SCORE_BASIS = "weighted-v1"

_DENSE_COLLECTION_POLICY = "qdrant-v1"

_HYBRID_COLLECTION_POLICY = "hybrid-v1"

# The exact shape of a prompt label: ``S`` and a rank with no leading zero.
_CITATION_LABEL = re.compile(r"S[1-9][0-9]*\Z")



@dataclass(frozen=True, slots=True)
class NativeLibraryCitation:
    """Display-safe durable citation for one delivered Raven answer.

    Only candidates the delivered answer cited become citations; every other
    retrieved candidate stays recorded for audit and is never displayed.
    ``label`` is ``S<rank>``, the same label the prompt gave the model and the
    answer text cites, so a displayed citation is never renumbered.

    The DTO intentionally excludes original paths, source URLs, extracted text,
    vector payloads, private-resource identifiers, and score internals.
    """

    label: str
    title: str
    page_number_zero_based: int | None
    page_numbers_zero_based: tuple[int, ...] | None
    rank: int
    scope: str
    reranker_score: float | None = None


@dataclass(frozen=True, slots=True)
class _NativeLibraryScoreProvenance:
    """Validated physical scoring evidence copied into an analytics row."""

    collection_name: str
    vector_score: float | None
    sparse_score: float | None
    fused_rank_score: float | None
    score_basis: str
    collection_policy_version: str

    @property
    def is_dense(self) -> bool:
        return self.score_basis == _DENSE_SCORE_BASIS


def _canonical_page_metadata(pages: tuple[int, ...]) -> str:
    return json.dumps(list(pages), separators=(",", ":"))


def _canonical_source_spans(spans: tuple[object, ...]) -> str:
    return json.dumps([span.as_dict() for span in spans], sort_keys=True, separators=(",", ":"))


def _stored_page_metadata(*, page: object, pages_json: object, source_spans_json: object) -> tuple[tuple[int, ...], tuple[object, ...]]:
    """Read nullable v3 columns while preserving pre-span native rows."""

    if pages_json is None and source_spans_json is None:
        metadata = normalize_chunk_page_metadata(page=page)
    else:
        if not isinstance(pages_json, str) or not isinstance(source_spans_json, str):
            raise NativeAnswerEvidenceConflict("native library stored page provenance is invalid")
        try:
            pages = json.loads(pages_json)
            spans = json.loads(source_spans_json)
        except (TypeError, ValueError) as error:
            raise NativeAnswerEvidenceConflict("native library stored page provenance is invalid") from error
        if not isinstance(pages, list) or not isinstance(spans, list):
            raise NativeAnswerEvidenceConflict("native library stored page provenance is invalid")
        try:
            metadata = normalize_chunk_page_metadata(page=page, pages=pages, source_spans=spans)
        except Exception as error:
            raise NativeAnswerEvidenceConflict("native library stored page provenance is invalid") from error
    return metadata.pages, metadata.source_spans



class NativeAnswerEvidenceRepository:
    """Record and read native answer provenance.  Never commits."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_native_library_retrieval_results(
        self, *, job_id: UUID, lease_fence: int, question: VerifiedRavenSource,
        generation_run_id: UUID, sources: tuple[object, ...], cited_labels: Sequence[str],
        provider: str = "qdrant",
    ) -> tuple[RetrievalResult, ...]:
        """Persist exact physical retrieval provenance for a native invocation.

        ``generation_run_id`` is the in-process id of the model call that
        received ``sources``; it keys the deterministic row ids so one attempt
        replays idempotently, and is not stored as a column.

        Every candidate sent to the model is recorded for audit; ``cited``
        marks only those whose prompt label ``S<rank>`` the delivered answer
        cited (``cited_labels``).  The argument is required with no default,
        so a caller that forgets it fails loudly instead of silently recording
        every candidate as uncited.  Labels are validated before any write: a
        label that was not sent, is malformed or repeats is a conflict.  The
        flag is part of the immutable provenance, so a replay that disagrees
        about it is a conflict too.

        A dense score, sparse score, and RRF rank have different meanings.  A
        sparse-only hybrid result therefore leaves ``vector_score`` null; RRF
        is stored only in ``fused_rank_score`` and can never be presented as a
        vector similarity.  Legacy dense rows with the new nullable columns
        absent remain readable/idempotent.
        """
        if not sources:
            return ()
        cited_set = self._validated_cited_labels(cited_labels=cited_labels, sources=sources)
        reference = self._question_reference(question)
        job = self._session.scalar(select(RagChatJob).where(RagChatJob.id == job_id).with_for_update())
        if (
            job is None or job.kind != "answer" or job.chat_id is not None
            or job.state != "generating" or job.lease_fence != lease_fence
            or (job.owner_user_id, job.site, job.channel_id, job.question_message_id, job.source_revision)
            != (reference.owner_user_id, reference.site, reference.channel_id, reference.message_id, question.source_revision)
            or job.rag_library_selection_json is None
        ):
            raise NativeAnswerEvidenceConflict("native library retrieval job is not the active exact source")
        if not isinstance(generation_run_id, UUID):
            raise NativeAnswerEvidenceConflict("native library generation run id is invalid")
        request_id = uuid5(NAMESPACE_URL, f"native-library-retrieval-v1:{job_id}:{generation_run_id}")
        result_ids = [
            uuid5(NAMESPACE_URL, f"native-library-result-v2:{job_id}:{generation_run_id}:{getattr(source, 'collection_name', None)}:{getattr(source, 'point_id', None)}:{rank}")
            for rank, source in enumerate(sources, start=1)
        ]
        existing = {row.id: row for row in self._session.scalars(
            select(RetrievalResult).where(RetrievalResult.id.in_(result_ids))
        )}
        rows: list[RetrievalResult] = []
        for rank, source in enumerate(sources, start=1):
            resource_id, version_id = getattr(source, "resource_id", None), getattr(source, "version_id", None)
            chunk_index, page = getattr(source, "chunk_index", None), getattr(source, "page", None)
            try:
                page_metadata = normalize_chunk_page_metadata(
                    page=page,
                    pages=getattr(source, "pages", None),
                    source_spans=getattr(source, "source_spans", None),
                )
            except Exception as error:
                raise NativeAnswerEvidenceConflict("native library source page provenance is invalid") from error
            page, pages_json, source_spans_json = (
                page_metadata.page,
                _canonical_page_metadata(page_metadata.pages),
                _canonical_source_spans(page_metadata.source_spans),
            )
            scope, owner = getattr(source, "scope", None), getattr(source, "owner_user_id", None)
            point_id, collection_name = getattr(source, "point_id", None), getattr(source, "collection_name", None)
            reranker_score = getattr(source, "reranker_score", None)
            score_provenance = self._native_library_score_provenance(source=source, scope=scope)
            if (
                not isinstance(resource_id, UUID) or not isinstance(version_id, UUID)
                or not isinstance(chunk_index, int) or isinstance(chunk_index, bool) or chunk_index < 0
                or (page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 0))
                or scope not in _DENSE_COLLECTIONS
                or not isinstance(point_id, UUID)
                or collection_name != score_provenance.collection_name
                or (scope == "private" and owner != reference.owner_user_id)
                or (scope == "public" and owner is not None)
                or not self._finite_optional_score(reranker_score)
            ):
                raise NativeAnswerEvidenceConflict("native library source provenance is invalid")
            cited = f"S{rank}" in cited_set
            result_id = result_ids[rank - 1]
            key = canonical_raven_provenance_key(
                record_type="native_library_retrieval",
                values=(reference.owner_user_id, reference.site, reference.channel_id, reference.message_id,
                        str(question.source_revision), str(generation_run_id), str(resource_id), str(version_id),
                        collection_name, str(point_id), str(rank)),
            )
            expected = (
                reference.owner_user_id, reference.site, reference.channel_id, reference.message_id,
                question.source_revision, key, resource_id, version_id, page, scope, request_id,
                provider, collection_name, str(resource_id), str(point_id), rank,
                score_provenance.vector_score,
                float(reranker_score) if reranker_score is not None else None,
                score_provenance.sparse_score,
                score_provenance.fused_rank_score,
                score_provenance.score_basis,
                score_provenance.collection_policy_version,
            )
            row = existing.get(result_id)
            if row is not None:
                actual = (
                    row.raven_owner_user_id, row.raven_site, row.raven_channel_id, row.raven_query_message_id,
                    row.raven_source_revision, row.raven_provenance_key, row.rag_library_resource_id,
                    row.rag_library_version_id, row.rag_library_page, row.rag_library_scope,
                    row.retrieval_request_id, row.provider, row.collection_name,
                    row.document_id, row.chunk_id, row.selected_rank, row.vector_score, row.reranker_score,
                    row.sparse_score, row.fused_rank_score, row.score_basis, row.collection_policy_version,
                )
                stored_page_metadata = _stored_page_metadata(
                    page=row.rag_library_page,
                    pages_json=row.rag_library_pages_json,
                    source_spans_json=row.rag_library_source_spans_json,
                )
                # Rows recorded before the nullable hybrid migration have no
                # basis fields.  They mean the only historical backend: raw
                # dense qdrant-v1.  Preserve replay safety without rewriting
                # them or imputing score fields.
                legacy_dense = (
                    actual[:18] == expected[:18]
                    and actual[18:] == (None, None, None, None)
                    and score_provenance.is_dense
                )
                # ``cited`` is compared outside the tuples so the legacy-dense
                # slice positions above stay exactly what they were.
                if (
                    row.chat_id is not None
                    or row.cited != cited
                    or (actual != expected and not legacy_dense)
                    or stored_page_metadata != (page_metadata.pages, page_metadata.source_spans)
                ):
                    raise NativeAnswerEvidenceConflict("native library retrieval result conflicts with immutable provenance")
                rows.append(row)
                continue
            row = RetrievalResult(
                id=result_id, chat_id=None, raven_owner_user_id=reference.owner_user_id, raven_site=reference.site,
                raven_channel_id=reference.channel_id, raven_query_message_id=reference.message_id,
                raven_source_revision=question.source_revision, raven_provenance_key=key,
                rag_library_resource_id=resource_id, rag_library_version_id=version_id,
                rag_library_page=page, rag_library_pages_json=pages_json,
                rag_library_source_spans_json=source_spans_json, rag_library_scope=scope, query_message_id=None,
                retrieval_request_id=request_id, provider=provider,
                collection_name=collection_name, document_id=str(resource_id), chunk_id=str(point_id),
                selected_rank=rank, vector_score=score_provenance.vector_score,
                reranker_score=float(reranker_score) if reranker_score is not None else None,
                sparse_score=score_provenance.sparse_score,
                fused_rank_score=score_provenance.fused_rank_score,
                score_basis=score_provenance.score_basis,
                collection_policy_version=score_provenance.collection_policy_version,
                cited=cited,
            )
            self._session.add(row); rows.append(row)
        return tuple(rows)

    @staticmethod
    def _validated_cited_labels(*, cited_labels: Sequence[str], sources: tuple[object, ...]) -> frozenset[str]:
        """Prove the cited labels are a duplicate-free subset of the prompt's.

        A source's own ``label``, when it carries one, must be ``S<rank>``:
        that proves the label the model saw is the label that will be shown.
        """
        if isinstance(cited_labels, (str, bytes)):
            raise NativeAnswerEvidenceConflict("native library cited labels are invalid")
        labels = tuple(cited_labels)
        if (
            any(not isinstance(label, str) or not _CITATION_LABEL.match(label) for label in labels)
            or len(set(labels)) != len(labels)
        ):
            raise NativeAnswerEvidenceConflict("native library cited labels are invalid")
        sent = {f"S{rank}" for rank in range(1, len(sources) + 1)}
        if not set(labels) <= sent:
            raise NativeAnswerEvidenceConflict("native library cited labels were not sent to the model")
        for rank, source in enumerate(sources, start=1):
            label = getattr(source, "label", None)
            if label is not None and label != f"S{rank}":
                raise NativeAnswerEvidenceConflict("native library source label does not match its rank")
        return frozenset(labels)

    @staticmethod
    def _finite_optional_score(value: object) -> bool:
        return value is None or (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and isfinite(float(value))
        )

    @staticmethod
    def _native_library_score_provenance(*, source: object, scope: object) -> "_NativeLibraryScoreProvenance":
        """Validate the finite backend policy before any analytics insert."""
        score_basis = getattr(source, "score_basis", _DENSE_SCORE_BASIS)
        policy = getattr(source, "collection_policy_version", _DENSE_COLLECTION_POLICY)
        raw_dense = getattr(source, "score", None)
        sparse = getattr(source, "sparse_score", None)
        fused = getattr(source, "fused_rank_score", None)
        if scope not in _DENSE_COLLECTIONS:
            raise NativeAnswerEvidenceConflict("native library source provenance is invalid")
        if score_basis == _DENSE_SCORE_BASIS and policy == _DENSE_COLLECTION_POLICY:
            if (
                not isinstance(raw_dense, (int, float)) or isinstance(raw_dense, bool)
                or not isfinite(float(raw_dense)) or not -1.0 <= float(raw_dense) <= 1.0
                or sparse is not None or fused is not None
            ):
                raise NativeAnswerEvidenceConflict("native dense library score provenance is invalid")
            return _NativeLibraryScoreProvenance(
                collection_name=_DENSE_COLLECTIONS[scope], vector_score=float(raw_dense),
                sparse_score=None, fused_rank_score=None, score_basis=score_basis,
                collection_policy_version=policy,
            )
        if score_basis in (_HYBRID_SCORE_BASIS, _HYBRID_WEIGHTED_SCORE_BASIS) and policy == _HYBRID_COLLECTION_POLICY:
            if (
                not NativeAnswerEvidenceRepository._finite_optional_score(raw_dense)
                or (raw_dense is not None and not -1.0 <= float(raw_dense) <= 1.0)
                or not NativeAnswerEvidenceRepository._finite_optional_score(sparse)
                or (sparse is not None and float(sparse) < 0)
                or raw_dense is None and sparse is None
                or not isinstance(fused, (int, float)) or isinstance(fused, bool)
                # RRF uses k=2 and at most the dense+sparse lists, so a
                # fused rank is strictly positive and cannot exceed 1.
                or not isfinite(float(fused)) or float(fused) <= 0
                or (score_basis == _HYBRID_SCORE_BASIS and float(fused) > 1)
            ):
                raise NativeAnswerEvidenceConflict("native hybrid library score provenance is invalid")
            return _NativeLibraryScoreProvenance(
                collection_name=_HYBRID_COLLECTIONS[scope],
                vector_score=float(raw_dense) if raw_dense is not None else None,
                sparse_score=float(sparse) if sparse is not None else None,
                fused_rank_score=float(fused), score_basis=score_basis,
                collection_policy_version=policy,
            )
        raise NativeAnswerEvidenceConflict("native library score policy is invalid")

    def list_delivered_native_library_citations(
        self, *, question: VerifiedRavenSource
    ) -> tuple[NativeLibraryCitation, ...]:
        """Read citations only for this exact delivered source revision.

        A route must resolve the question through the native reader first; this
        repository then repeats durable owner/site/channel/revision checks and
        never performs a latest-by-message lookup.
        """

        reference = self._question_reference(question)
        job_key = RagChatJobRepository.job_key_for(
            kind="answer", site=reference.site, channel_id=reference.channel_id,
            question_message_id=reference.message_id, source_revision=question.source_revision,
        )
        job = self._session.scalar(
            select(RagChatJob).where(
                RagChatJob.job_key == job_key,
                RagChatJob.kind == "answer",
                RagChatJob.chat_id.is_(None),
                RagChatJob.state == "delivered",
                RagChatJob.owner_user_id == reference.owner_user_id,
                RagChatJob.site == reference.site,
                RagChatJob.channel_id == reference.channel_id,
                RagChatJob.question_message_id == reference.message_id,
                RagChatJob.source_revision == question.source_revision,
            )
        )
        if job is None or job.rag_library_selection_json is None:
            raise NativeAnswerEvidenceNotFound("native library citations are not available for this source")
        return self._native_library_citations_for_job(job=job, reference=reference, source_revision=question.source_revision)

    def list_delivered_native_library_citations_for_reply(
        self, *, answer: RavenMessageRef
    ) -> tuple[NativeLibraryCitation, ...]:
        """Read safe citations by one delivered native reply identifier.

        The caller must construct ``answer`` from an authenticated, verified
        owner/site/channel context.  The reply identifier alone is never used:
        the lookup is constrained to that exact conversation and a delivered
        answer job, then follows its immutable question revision.
        """

        reference = RavenMessageRef(
            owner_user_id=validate_access_user_id(answer.owner_user_id),
            site=answer.site,
            channel_id=answer.channel_id,
            message_id=answer.message_id,
        )
        job = self._session.scalar(
            select(RagChatJob).where(
                RagChatJob.kind == "answer",
                RagChatJob.chat_id.is_(None),
                RagChatJob.state == "delivered",
                RagChatJob.owner_user_id == reference.owner_user_id,
                RagChatJob.site == reference.site,
                RagChatJob.channel_id == reference.channel_id,
                RagChatJob.raven_reply_message_id == reference.message_id,
            )
        )
        if job is None or job.rag_library_selection_json is None:
            raise NativeAnswerEvidenceNotFound("native library citations are not available for this reply")
        question = RavenMessageRef(
            owner_user_id=reference.owner_user_id,
            site=reference.site,
            channel_id=reference.channel_id,
            message_id=job.question_message_id,
        )
        return self._native_library_citations_for_job(
            job=job,
            reference=question,
            source_revision=job.source_revision,
        )

    def native_library_citation_state_for_reply(self, *, answer: RavenMessageRef) -> str:
        """Return a retry-safe citation state for one authenticated reply.

        ``pending`` is deliberately limited to a library-selected reply whose
        delivery receipt is still in flight.  Terminal non-library, failed,
        and unknown replies are ``none`` so a bridge never polls them forever.
        A delivered selected reply is ``available`` even when retrieval found
        no displayable citations.
        """

        reference = RavenMessageRef(
            owner_user_id=validate_access_user_id(answer.owner_user_id),
            site=answer.site,
            channel_id=answer.channel_id,
            message_id=answer.message_id,
        )
        job = self._session.scalar(
            select(RagChatJob).where(
                RagChatJob.kind == "answer",
                RagChatJob.chat_id.is_(None),
                RagChatJob.owner_user_id == reference.owner_user_id,
                RagChatJob.site == reference.site,
                RagChatJob.channel_id == reference.channel_id,
                RagChatJob.raven_reply_message_id == reference.message_id,
            )
        )
        if job is None or job.rag_library_selection_json is None:
            return "none"
        if job.state == "delivered":
            return "available"
        if job.state in {"answered", "delivering"}:
            return "pending"
        return "none"

    def _native_library_citations_for_job(
        self,
        *,
        job: RagChatJob,
        reference: RavenMessageRef,
        source_revision: int,
    ) -> tuple[NativeLibraryCitation, ...]:
        """Project only display-safe fields of the cited candidates of a job.

        Uncited candidates stay recorded for audit and are never displayed.
        The label stays ``S<rank>``: it is never renumbered, so it matches the
        marker in the delivered answer text.
        """

        rows = self._session.execute(
            select(RetrievalResult.selected_rank, RetrievalResult.rag_library_page,
                   RetrievalResult.rag_library_pages_json, RetrievalResult.rag_library_source_spans_json,
                   RetrievalResult.rag_library_scope, RagLibraryResource.title, RetrievalResult.reranker_score)
            .join(RagLibraryResource, RagLibraryResource.id == RetrievalResult.rag_library_resource_id)
            .where(
                RetrievalResult.chat_id.is_(None),
                RetrievalResult.raven_owner_user_id == reference.owner_user_id,
                RetrievalResult.raven_site == reference.site,
                RetrievalResult.raven_channel_id == reference.channel_id,
                RetrievalResult.raven_query_message_id == reference.message_id,
                RetrievalResult.raven_source_revision == source_revision,
                RetrievalResult.cited.is_(True),
                # Citation display is a current access surface. Retain durable
                # provenance for audit, but do not disclose title/page metadata
                # after private deletion or public withdrawal.
                or_(
                    (RagLibraryResource.scope == "private") & (RagLibraryResource.publication_state == "private"),
                    (RagLibraryResource.scope == "public") & (RagLibraryResource.publication_state == "published"),
                ),
            )
            .order_by(RetrievalResult.selected_rank.asc())
        ).all()
        citations: list[NativeLibraryCitation] = []
        for rank, page, pages_json, source_spans_json, scope, title, reranker_score in rows:
            pages, _spans = _stored_page_metadata(
                page=page, pages_json=pages_json, source_spans_json=source_spans_json,
            )
            if (
                not isinstance(rank, int)
                or rank < 1
                or scope not in {"public", "private"}
                or not isinstance(title, str)
                or not title.strip()
                or (page is not None and (not isinstance(page, int) or page < 0))
                or not self._finite_optional_score(reranker_score)
            ):
                raise NativeAnswerEvidenceConflict("native library citation provenance is invalid")
            citation_pages = pages if len(pages) > 1 else None
            citations.append(NativeLibraryCitation(
                f"S{rank}", title, page, citation_pages, rank, scope,
                float(reranker_score) if reranker_score is not None else None,
            ))
        return tuple(citations)

    @staticmethod
    def _conversation_reference(source: VerifiedRavenSource) -> RavenConversationRef:
        return RavenConversationRef(
            owner_user_id=validate_access_user_id(source.owner_user_id),
            site=source.site,
            channel_id=source.conversation_channel_id,
        )

    def _question_reference(self, source: VerifiedRavenSource) -> RavenMessageRef:
        if source.role != "user":
            raise NativeAnswerEvidenceNotFound("native training question is not a verified user source")
        return RavenMessageRef(**self._conversation_reference(source).model_dump(), message_id=source.message_id)
