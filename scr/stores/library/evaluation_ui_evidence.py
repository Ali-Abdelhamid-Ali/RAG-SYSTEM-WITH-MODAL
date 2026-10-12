"""Read-only durable evidence importer for the two reserved UI cases.

This module never talks to Raven, Qdrant, or a model provider.  It converts
already committed native job, model-run, retrieval, and immutable-library rows
into the narrow evidence object accepted by the restricted evaluation ledger.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
from typing import Callable, Mapping
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from scr.DB.models.model_run import ModelRun
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryVersion
from scr.DB.models.retrieval_result import RetrievalResult
from scr.DB.schemas.native_library import NativeAnswerDecision, NativeLibrarySelection

from .evaluation import (
    EvaluationCase,
    EvaluationContractError,
    EvaluationExecution,
    EvaluationGeneration,
    evaluation_selection_binding_digest,
    EvaluationHit,
    VerifiedUiEvaluationEvidence,
    approved_evaluation_collections,
)
from .evaluation_runtime import SourcePageAnchorResolver
from .pipeline import deterministic_point_id
from .retrieval_context import LibrarySource, SOURCE_GROUNDED_PROMPT_VERSION


_ANSWER_REASON_MODEL = "model"
_ANSWER_INVOCATION_KIND = "answer"
_ANSWER_PROMPT_VERSIONS = frozenset({
    "raven-native-library-answer-v2",
    # Named explicitly so evidence written under v4 stays readable after the
    # shared constant moved to v5 (M5.3).
    "raven-native-library-answer-v4",
    SOURCE_GROUNDED_PROMPT_VERSION,
    "raven-native-image-observation-v1",
})
_KNOWN_USAGE_SOURCES = frozenset({"upstream_reported", "gateway_reported"})


@dataclass(frozen=True, slots=True)
class FrozenMediaAsset:
    """Immutable image identity from the reviewed source manifest."""

    asset_id: str
    sha256: str
    media_type: str


def load_frozen_media_assets(path: Path) -> dict[str, FrozenMediaAsset]:
    """Load only bounded image digest metadata from the frozen manifest."""

    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EvaluationContractError("frozen evaluation media manifest is invalid") from error
    assets = value.get("media_assets") if isinstance(value, dict) else None
    if not isinstance(assets, list):
        raise EvaluationContractError("frozen evaluation media manifest is invalid")
    result: dict[str, FrozenMediaAsset] = {}
    for item in assets:
        if not isinstance(item, dict):
            raise EvaluationContractError("frozen evaluation media manifest is invalid")
        asset_id, digest, media_type = item.get("id"), item.get("sha256"), item.get("format")
        if (
            not isinstance(asset_id, str) or not asset_id or len(asset_id) > 255
            or not isinstance(digest, str) or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
            or media_type not in {"image/jpeg", "image/png", "image/webp"}
            or asset_id in result
        ):
            raise EvaluationContractError("frozen evaluation media manifest is invalid")
        result[asset_id] = FrozenMediaAsset(asset_id=asset_id, sha256=digest, media_type=media_type)
    return result


@dataclass(frozen=True, slots=True)
class UiEvaluationEvidenceRequest:
    """Opaque identifiers returned by one already-observed UI answer."""

    case_id: str
    owner_user_id: str
    site: str
    channel_id: str
    job_id: UUID
    model_run_id: UUID | None
    question_message_id: str
    source_revision: int
    raven_reply_message_id: str
    image_attachment_id: str | None = None

    @classmethod
    def from_json(cls, value: object) -> "UiEvaluationEvidenceRequest":
        if not isinstance(value, dict) or set(value) - {
            "case_id", "owner_user_id", "site", "channel_id", "job_id", "model_run_id",
            "question_message_id", "source_revision", "raven_reply_message_id", "image_attachment_id",
        }:
            raise EvaluationContractError("UI evidence request is invalid")
        try:
            job_id = UUID(value["job_id"])
            model_run_id = UUID(value["model_run_id"]) if value.get("model_run_id") is not None else None
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise EvaluationContractError("UI evidence request is invalid") from error
        text_fields = ("case_id", "owner_user_id", "site", "channel_id", "question_message_id", "raven_reply_message_id")
        if not all(isinstance(value.get(name), str) and value[name] and len(value[name]) <= 255 for name in text_fields):
            raise EvaluationContractError("UI evidence request is invalid")
        revision = value.get("source_revision")
        attachment = value.get("image_attachment_id")
        if (
            not isinstance(revision, int) or isinstance(revision, bool) or revision < 0
            or (attachment is not None and (not isinstance(attachment, str) or not attachment or len(attachment) > 255))
        ):
            raise EvaluationContractError("UI evidence request is invalid")
        return cls(
            case_id=value["case_id"], owner_user_id=value["owner_user_id"], site=value["site"],
            channel_id=value["channel_id"], job_id=job_id, model_run_id=model_run_id,
            question_message_id=value["question_message_id"], source_revision=revision,
            raven_reply_message_id=value["raven_reply_message_id"], image_attachment_id=attachment,
        )


def read_verified_ui_evaluation_evidence(
    *,
    session_factory: Callable[[], Session],
    request: UiEvaluationEvidenceRequest,
    case: EvaluationCase,
    anchor_resolver: SourcePageAnchorResolver,
    media_assets: Mapping[str, FrozenMediaAsset] | None = None,
    collection_policy_version: str = "qdrant-v1",
    expected_selection: NativeLibrarySelection,
    expected_private_versions: Mapping[UUID, UUID],
    allowed_version_ids: frozenset[UUID],
) -> VerifiedUiEvaluationEvidence:
    """Read one delivered native answer and reject every ambiguous linkage."""
    if request.case_id != case.case_id:
        raise EvaluationContractError("UI evidence case does not match the frozen fixture")
    with session_factory() as session:
        job = session.get(RagChatJob, request.job_id)
        _validate_job(job=job, request=request, case=case)
        assert job is not None  # narrows for static readers after validation.
        selection = _selection_for_job(job)
        _validate_selection_scope(selection=selection, expected_selection=expected_selection, case=case)
        if job.answer_reason in {"clarification", "no_context"}:
            return _model_free_evidence(session=session, job=job, request=request, case=case, selection=selection)
        if request.model_run_id is None:
            raise EvaluationContractError("model UI evidence requires its actual model run")
        run = session.get(ModelRun, request.model_run_id)
        _validate_run(run=run, job=job, request=request)
        assert run is not None
        selection = _selection_for_job(job)
        _validate_selection_scope(selection=selection, expected_selection=expected_selection, case=case)
        _validate_image(
            selection=selection, request=request, case=case, run=run,
            media_assets=media_assets or {},
        )
        results = tuple(session.scalars(
            select(RetrievalResult)
            .where(
                RetrievalResult.chat_id.is_(None),
                RetrievalResult.model_run_id == run.id,
                RetrievalResult.raven_owner_user_id == request.owner_user_id,
                RetrievalResult.raven_site == request.site,
                RetrievalResult.raven_channel_id == request.channel_id,
                RetrievalResult.raven_query_message_id == request.question_message_id,
                RetrievalResult.raven_source_revision == request.source_revision,
            )
            .order_by(RetrievalResult.selected_rank.asc(), RetrievalResult.id.asc())
        ))
        allowed_collections = approved_evaluation_collections(collection_policy_version)
        hits = tuple(
            _evidence_hit(
                session=session, row=row, request=request, anchor_resolver=anchor_resolver,
                allowed_collections=allowed_collections, collection_policy_version=collection_policy_version,
                expected_private_versions=expected_private_versions, allowed_version_ids=allowed_version_ids,
            )
            for row in results
        )
        related_runs = _related_native_runs(session=session, request=request)
        generation = EvaluationGeneration(
            answer=job.answer_content or "",
            provider=run.provider,
            configured_model=run.configured_model,
            returned_model=run.returned_model,
            finish_reason=run.finish_reason,
            latency_ms=run.latency_ms,
            input_tokens=run.input_tokens,
            output_tokens=run.output_tokens,
            total_tokens=run.total_tokens,
            prompt_version=run.prompt_version or "unknown",
            usage_source=run.usage_source,
        )
    return VerifiedUiEvaluationEvidence(
        case_id=case.case_id,
        execution=EvaluationExecution(status="completed", hits=hits, generation=generation),
        job_id=request.job_id,
        question_message_id=request.question_message_id,
        source_revision=request.source_revision,
        raven_reply_message_id=request.raven_reply_message_id,
        model_run_id=request.model_run_id,
        related_model_runs=related_runs,
        image_attachment_id=request.image_attachment_id,
    )


def _model_free_evidence(
    *, session: Session, job: RagChatJob, request: UiEvaluationEvidenceRequest,
    case: EvaluationCase, selection: NativeLibrarySelection,
) -> VerifiedUiEvaluationEvidence:
    try:
        decision = NativeAnswerDecision.from_canonical_json(job.answer_decision_json or "")
    except ValueError as error:
        raise EvaluationContractError("model-free UI evidence lacks a valid durable decision") from error
    if (
        decision.outcome != job.answer_reason
        or job.generation_started_at is not None
        or decision.outcome not in {"clarification", "no_context"}
        or request.model_run_id is not None
        or selection.images or request.image_attachment_id is not None or case.media_asset_id is not None
    ):
        raise EvaluationContractError("model-free UI evidence has contradictory decision or media")
    related_runs = _related_native_runs(session=session, request=request)
    # Failed/ambiguous answer attempts also contradict a provider-free result.
    logical_answer_run = session.scalar(select(ModelRun.id).where(
        ModelRun.logical_request_id == str(job.id), ModelRun.invocation_kind == "answer",
    ).limit(1))
    if logical_answer_run is not None or any(row["invocation_kind"] == "answer" for row in related_runs):
        raise EvaluationContractError("model-free UI evidence contains an answer model run")
    # Current native persistence stores SELECTED sources only after a model run;
    # it has no rejected-candidate telemetry discriminator. Do not relabel rows.
    selected = session.scalar(select(RetrievalResult.id).where(
        RetrievalResult.chat_id.is_(None),
        RetrievalResult.raven_owner_user_id == request.owner_user_id,
        RetrievalResult.raven_site == request.site,
        RetrievalResult.raven_channel_id == request.channel_id,
        RetrievalResult.raven_query_message_id == request.question_message_id,
        RetrievalResult.raven_source_revision == request.source_revision,
    ).limit(1))
    if selected is not None:
        raise EvaluationContractError("model-free UI evidence contains selected retrieval sources")
    return VerifiedUiEvaluationEvidence(
        case_id=case.case_id,
        execution=EvaluationExecution(status=decision.outcome, hits=(), generation=None, terminal_text=job.answer_content),
        job_id=request.job_id, question_message_id=request.question_message_id,
        source_revision=request.source_revision, raven_reply_message_id=request.raven_reply_message_id,
        model_run_id=None, related_model_runs=related_runs,
    )


def _validate_job(*, job: RagChatJob | None, request: UiEvaluationEvidenceRequest, case: EvaluationCase) -> None:
    if (
        job is None
        or job.kind != "answer"
        or job.chat_id is not None
        or job.state != "delivered"
        or job.answer_reason not in {_ANSWER_REASON_MODEL, "clarification", "no_context"}
        or not isinstance(job.answer_content, str)
        or not job.answer_content.strip()
        or job.answer_content_digest != sha256(job.answer_content.encode("utf-8")).hexdigest()
        or job.rag_library_selection_json is None
        or job.rag_library_selection_digest is None
        or (job.owner_user_id, job.site, job.channel_id, job.question_message_id, job.source_revision, job.raven_reply_message_id)
        != (request.owner_user_id, request.site, request.channel_id, request.question_message_id, request.source_revision, request.raven_reply_message_id)
        or job.question != case.prompt
        or job.question_digest != sha256(case.prompt.encode("utf-8")).hexdigest()
    ):
        raise EvaluationContractError("UI evidence is not the exact delivered native answer")


def _validate_selection_scope(
    *, selection: NativeLibrarySelection, expected_selection: NativeLibrarySelection, case: EvaluationCase,
) -> None:
    """Validate the pre-send library scope, then separately validate UI media.

    Raven assigns an image attachment and source message ID only during the
    real send, so an exact full selection digest cannot be known at reservation
    time.  The frozen scope binding intentionally excludes image transport.
    """
    if evaluation_selection_binding_digest(selection) != evaluation_selection_binding_digest(expected_selection):
        raise EvaluationContractError("UI evidence selection does not match the frozen source scope")
    if case.media_asset_id is None and selection.images:
        raise EvaluationContractError("non-image UI evidence carries an attachment")
    if case.media_asset_id is not None and len(selection.images) != 1:
        raise EvaluationContractError("image UI evidence lacks its immutable selection attachment")


def _validate_run(*, run: ModelRun | None, job: RagChatJob, request: UiEvaluationEvidenceRequest) -> None:
    usage = () if run is None else (run.input_tokens, run.output_tokens, run.total_tokens)
    known_usage = run is not None and run.usage_source in _KNOWN_USAGE_SOURCES
    usage_is_complete = all(isinstance(value, int) and not isinstance(value, bool) and value >= 0 for value in usage)
    usage_is_consistent = usage_is_complete and run is not None and run.total_tokens == run.input_tokens + run.output_tokens
    usage_is_unavailable = run is not None and run.usage_source == "unavailable" and all(value is None for value in usage)
    if (
        run is None
        or run.chat_id is not None
        or run.invocation_kind != _ANSWER_INVOCATION_KIND
        or run.outcome != "succeeded"
        or run.prompt_version not in _ANSWER_PROMPT_VERSIONS
        or not (usage_is_unavailable or known_usage and usage_is_consistent)
        or run.logical_request_id != str(job.id)
        or (run.raven_owner_user_id, run.raven_site, run.raven_channel_id,
            run.raven_triggering_message_id, run.raven_source_revision, run.raven_answer_message_id)
        != (request.owner_user_id, request.site, request.channel_id,
            request.question_message_id, request.source_revision, request.raven_reply_message_id)
    ):
        raise EvaluationContractError("UI evidence model run is not bound to the exact delivered answer")


def _selection_for_job(job: RagChatJob) -> NativeLibrarySelection:
    try:
        selection = NativeLibrarySelection.from_canonical_json(job.rag_library_selection_json or "")
    except ValueError as error:
        raise EvaluationContractError("UI evidence library selection is invalid") from error
    if selection.digest != job.rag_library_selection_digest:
        raise EvaluationContractError("UI evidence library selection digest conflicts")
    return selection


def _validate_image(
    *, selection: NativeLibrarySelection, request: UiEvaluationEvidenceRequest,
    case: EvaluationCase, run: ModelRun, media_assets: Mapping[str, FrozenMediaAsset],
) -> None:
    if case.media_asset_id is None:
        if request.image_attachment_id is not None or selection.images:
            raise EvaluationContractError("non-image UI evidence carries an attachment")
        return
    if request.image_attachment_id is None or len(selection.images) != 1:
        raise EvaluationContractError("image UI evidence lacks its immutable selection attachment")
    image = selection.images[0]
    if image.attachment_id != request.image_attachment_id or image.source_message_id != request.question_message_id or image.source_revision != request.source_revision:
        raise EvaluationContractError("image UI evidence attachment does not bind to the exact source")
    asset = media_assets.get(case.media_asset_id)
    if asset is None or image.sha256 != asset.sha256 or image.media_type != asset.media_type:
        raise EvaluationContractError("image UI evidence does not match the frozen media asset")
    # ModelRun deliberately stores metadata only.  Require an actual attached
    # request rather than trusting a selection that never reached MedMo.
    attachment = run.input_attachment
    if not isinstance(attachment, dict) or attachment.get("present") is not True:
        raise EvaluationContractError("image UI evidence was not sent to the model")


def _evidence_hit(
    *, session: Session, row: RetrievalResult, request: UiEvaluationEvidenceRequest,
    anchor_resolver: SourcePageAnchorResolver, allowed_collections: frozenset[str],
    collection_policy_version: str, expected_private_versions: Mapping[UUID, UUID],
    allowed_version_ids: frozenset[UUID],
) -> EvaluationHit:
    score_basis = row.score_basis or "raw_dense_cosine"
    row_policy = row.collection_policy_version or "qdrant-v1"
    if (
        not isinstance(row.rag_library_resource_id, UUID)
        or not isinstance(row.rag_library_version_id, UUID)
        or row.rag_library_version_id not in allowed_version_ids
        or row.rag_library_scope not in {"public", "private"}
        or row.collection_name not in allowed_collections
        or not isinstance(row.chunk_id, str)
        or row_policy != collection_policy_version
    ):
        raise EvaluationContractError("UI evidence retrieval provenance is invalid")
    if row_policy == "qdrant-v1":
        valid_score = (
            score_basis == "raw_dense_cosine"
            and isinstance(row.vector_score, (int, float))
            and not isinstance(row.vector_score, bool)
            and isfinite(float(row.vector_score))
            and -1 <= float(row.vector_score) <= 1
            and row.sparse_score is None and row.fused_rank_score is None
        )
    elif row_policy == "hybrid-v1":
        raw_dense_valid = row.vector_score is None or (
            isinstance(row.vector_score, (int, float)) and not isinstance(row.vector_score, bool)
            and isfinite(float(row.vector_score)) and -1 <= float(row.vector_score) <= 1
        )
        sparse_valid = row.sparse_score is None or (
            isinstance(row.sparse_score, (int, float)) and not isinstance(row.sparse_score, bool)
            and isfinite(float(row.sparse_score)) and float(row.sparse_score) >= 0
        )
        valid_score = (
            score_basis == "rrf-v1" and raw_dense_valid and sparse_valid
            and (row.vector_score is not None or row.sparse_score is not None)
            and isinstance(row.fused_rank_score, (int, float)) and not isinstance(row.fused_rank_score, bool)
            and isfinite(float(row.fused_rank_score)) and 0 < float(row.fused_rank_score) <= 1
        )
    else:
        valid_score = False
    if not valid_score:
        raise EvaluationContractError("UI evidence retrieval score provenance is invalid")
    expected_private_version = expected_private_versions.get(row.rag_library_resource_id)
    if row.rag_library_scope == "private" and expected_private_version != row.rag_library_version_id:
        raise EvaluationContractError("UI evidence private retrieval version does not match the frozen selection")
    version = session.get(RagLibraryVersion, row.rag_library_version_id)
    if version is None or version.resource_id != row.rag_library_resource_id or not isinstance(version.extraction_manifest, str):
        raise EvaluationContractError("UI evidence retrieval version is unavailable")
    try:
        manifest = json.loads(version.extraction_manifest)
        chunks = manifest["chunks"]
        point_id = UUID(row.chunk_id)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise EvaluationContractError("UI evidence retrieval manifest is invalid") from error
    if not isinstance(chunks, list):
        raise EvaluationContractError("UI evidence retrieval manifest is invalid")
    matches: list[tuple[int, int | None, str]] = []
    for item in chunks:
        if not isinstance(item, dict):
            continue
        index, page, text = item.get("index"), item.get("page"), item.get("text")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0 or not isinstance(text, str):
            continue
        if page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 0):
            continue
        if deterministic_point_id(collection_name=row.collection_name, version_id=version.id, chunk_index=index) == point_id:
            matches.append((index, page, text))
    if len(matches) != 1:
        raise EvaluationContractError("UI evidence point does not identify one retained chunk")
    index, page, text = matches[0]
    if row.rag_library_page != page:
        raise EvaluationContractError("UI evidence retrieval page conflicts with retained chunk")
    source_kwargs = {
        "sparse_score": float(row.sparse_score) if row.sparse_score is not None else None,
        "fused_rank_score": float(row.fused_rank_score) if row.fused_rank_score is not None else None,
        "score_basis": score_basis,
        "collection_policy_version": row_policy,
    }
    # B accepts the durable hybrid values now; A's source DTO lands in the
    # same shared workspace independently.  Keep this read adapter backward
    # compatible for a dense-only source DTO during that handoff.
    source_fields = getattr(LibrarySource, "__dataclass_fields__", {})
    source = LibrarySource(
        label=f"S{row.selected_rank}", resource_id=row.rag_library_resource_id, version_id=row.rag_library_version_id,
        course_ref="evaluation-bound", chapter_ref=None, scope=row.rag_library_scope, owner_user_id=(
            request.owner_user_id if row.rag_library_scope == "private" else None
        ), point_id=point_id, collection_name=row.collection_name, chunk_index=index, page=page,
        score=float(row.vector_score) if row.vector_score is not None else None,
        **{name: value for name, value in source_kwargs.items() if name in source_fields},
        reranker_score=row.reranker_score, text=text,
        text_digest=sha256(text.encode("utf-8")).hexdigest(),
    )
    return EvaluationHit(
        point_id=point_id, collection_name=row.collection_name, resource_id=row.rag_library_resource_id,
        version_id=row.rag_library_version_id, chunk_index=index, page=page,
        score=float(row.vector_score) if row.vector_score is not None else None,
        sparse_score=float(row.sparse_score) if row.sparse_score is not None else None,
        fused_rank_score=float(row.fused_rank_score) if row.fused_rank_score is not None else None,
        score_basis=score_basis, collection_policy_version=row_policy,
        source_page_anchor_id=anchor_resolver.resolve(source), citation_label=row.selected_rank,
    )


def _related_native_runs(*, session: Session, request: UiEvaluationEvidenceRequest) -> tuple[dict[str, object], ...]:
    """Return only directly source-bound runs; never guess title/summary links."""
    rows = session.scalars(
        select(ModelRun)
        .where(
            ModelRun.chat_id.is_(None),
            ModelRun.raven_owner_user_id == request.owner_user_id,
            ModelRun.raven_site == request.site,
            ModelRun.raven_channel_id == request.channel_id,
            ModelRun.raven_triggering_message_id == request.question_message_id,
            ModelRun.raven_source_revision == request.source_revision,
        )
        .order_by(ModelRun.started_at.asc(), ModelRun.id.asc())
    )
    return tuple({
        "model_run_id": str(row.id), "invocation_kind": row.invocation_kind, "outcome": row.outcome,
        "provider": row.provider, "configured_model": row.configured_model, "returned_model": row.returned_model,
        "finish_reason": row.finish_reason, "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens, "total_tokens": row.total_tokens,
        "usage_source": row.usage_source,
    } for row in rows)
