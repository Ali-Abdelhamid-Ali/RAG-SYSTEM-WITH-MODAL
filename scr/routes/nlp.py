"""Retrieval-only library search over SQL-authorized, leased versions."""

from hashlib import sha256
from math import isfinite
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from scr.observability import SafeStageTimer
from scr.routes.schemes.nlp import LibrarySearchHitResponse, LibrarySearchRequest, LibrarySearchResponse
from scr.stores.library.hybrid_qdrant import (
    HYBRID_INDEX_PROFILE,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridFusedSearchHit,
)
from scr.stores.library.qdrant import STUDENT_COLLECTION, UNIVERSITY_COLLECTION
from scr.integrations.library_api import LibraryApiService, library_error_http, resolve_library_actor
from scr.shared.service_auth import ServicePurpose

router = APIRouter(prefix="/nlp", tags=["nlp"])


@router.post("/search", response_model=LibrarySearchResponse)
async def search_library(request: Request, payload: LibrarySearchRequest) -> LibrarySearchResponse:
    """Run retrieval only over SQL-authorized, leased library versions.

    This route neither invokes MedMo generation nor writes embeddings.
    """

    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
    pipeline = getattr(request.app.state, "rag_library_search_pipeline", None)
    if pipeline is None:
        raise HTTPException(status_code=503, detail="library_search_not_configured")
    management = LibraryApiService(resolved.runtime).management
    holder = str(uuid4())
    candidates = []
    try:
        candidates = await run_in_threadpool(
            management.acquire_search_candidates,
            actor=resolved.actor, course_ref=payload.course_ref, holder=holder,
            chapter_refs=frozenset(payload.chapter_refs),
            private_resource_ids=frozenset(payload.private_resource_ids),
        )
        hits = await run_in_threadpool(
            pipeline.search,
            query=payload.query, candidates=candidates, owner_user_id=resolved.actor.owner_user_id,
            deadline_seconds=120, per_version_limit=8, limit=payload.limit,
        )
    except HTTPException:
        raise
    except Exception as error:
        raise library_error_http(error) from error
    finally:
        for candidate in candidates:
            release_timer = SafeStageTimer.begin("sql_transaction_scope", count=1)
            try:
                await run_in_threadpool(
                    management.release_search_candidate, lease_id=candidate.lease.id, holder=holder
                )
            except Exception as error:
                # Search access is over; a worker cleanup process will clear an
                # expired lease.  Never mask the request's primary outcome,
                # but retain a safe operational signal for the expired-lease
                # backstop.  SafeStageTimer records only the exception class.
                release_timer.fail(error)
            else:
                release_timer.end()
    candidates_by_version = {candidate.version_id: candidate for candidate in candidates}
    items: list[LibrarySearchHitResponse] = []
    for hit in hits:
        try:
            items.append(_library_search_response_hit(
                hit=hit, candidates_by_version=candidates_by_version, owner_user_id=resolved.actor.owner_user_id
            ))
        except (KeyError, TypeError, ValueError):
            raise HTTPException(status_code=503, detail="library_search_result_invalid") from None
    return LibrarySearchResponse(items=items)


def _finite_optional_score(value: object, *, required: bool = False) -> float | None:
    if value is None and not required:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(float(value)):
        raise ValueError("library score is invalid")
    return float(value)


def _dense_cosine_score(value: object) -> float:
    score = _finite_optional_score(value, required=True)
    if score is None or not -1 <= score <= 1:
        raise ValueError("library dense score is invalid")
    return score


def _library_search_response_hit(
    *, hit: object, candidates_by_version: dict[UUID, object], owner_user_id: str
) -> LibrarySearchHitResponse:
    """Translate only profile-matched, already-validated search evidence.

    Dense similarity and hybrid RRF rank deliberately remain separate: a
    sparse-only hybrid result reports ``score=None`` instead of inventing a
    cosine value, while its positive RRF value is exposed only as ordering
    evidence.
    """

    payload_data = getattr(hit, "payload", None)
    if not isinstance(payload_data, dict):
        payload_data = dict(payload_data or {})
    version_id = UUID(str(payload_data["version_id"]))
    candidate = candidates_by_version[version_id]
    resource_id = UUID(str(payload_data["resource_id"]))
    text = payload_data["text"]
    text_digest = payload_data["text_digest"]
    chunk_index = payload_data["chunk_index"]
    page = payload_data.get("page")
    profile = getattr(candidate, "index_profile", "dense-v1")
    scope = getattr(candidate, "scope", None)
    if (
        resource_id != getattr(candidate, "resource_id")
        or payload_data.get("course_ref") != getattr(candidate, "course_ref")
        or payload_data.get("chapter_ref") != getattr(candidate, "chapter_ref")
        or payload_data.get("scope") != scope
        or not isinstance(text, str)
        or not text.strip()
        or not isinstance(text_digest, str)
        or len(text_digest) != 64
        or any(character not in "0123456789abcdef" for character in text_digest)
        or sha256(text.encode("utf-8")).hexdigest() != text_digest
        or not isinstance(chunk_index, int)
        or isinstance(chunk_index, bool)
        or chunk_index < 0
        or (page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 0))
        or (scope == "private" and payload_data.get("owner_user_id") != owner_user_id)
        or (scope == "public" and payload_data.get("owner_user_id") is not None)
    ):
        raise ValueError("library hit payload is invalid")
    if profile == "dense-v1":
        expected_collection = STUDENT_COLLECTION if scope == "private" else UNIVERSITY_COLLECTION if scope == "public" else None
        if expected_collection is None or isinstance(hit, HybridFusedSearchHit):
            raise ValueError("dense library hit profile is invalid")
        collection_name = getattr(hit, "collection_name", expected_collection)
        if collection_name in {None, ""}:
            collection_name = expected_collection
        if collection_name != expected_collection:
            raise ValueError("dense library collection is invalid")
        return LibrarySearchHitResponse(
            resource_id=getattr(candidate, "resource_id"), version_id=version_id,
            score=_dense_cosine_score(getattr(hit, "score", None)),
            score_basis="raw_dense_cosine", collection_policy_version="qdrant-v1",
            collection_name=collection_name, chunk_index=chunk_index, page=page, text=text,
        )
    if profile != HYBRID_INDEX_PROFILE or not isinstance(hit, HybridFusedSearchHit):
        raise ValueError("hybrid library hit profile is invalid")
    expected_collection = HYBRID_STUDENT_COLLECTION if scope == "private" else HYBRID_UNIVERSITY_COLLECTION if scope == "public" else None
    if expected_collection is None or hit.collection_name != expected_collection or payload_data.get("index_profile") != HYBRID_INDEX_PROFILE:
        raise ValueError("hybrid library collection is invalid")
    dense_score = _finite_optional_score(hit.dense_score)
    sparse_score = _finite_optional_score(hit.sparse_score)
    fused_rank_score = _finite_optional_score(hit.fused_rank_score, required=True)
    if (
        (dense_score is None and sparse_score is None)
        or (dense_score is not None and not -1 <= dense_score <= 1)
        or (sparse_score is not None and sparse_score < 0)
        or fused_rank_score is None
        or not 0 < fused_rank_score <= 1
    ):
        raise ValueError("hybrid library score is invalid")
    return LibrarySearchHitResponse(
        resource_id=getattr(candidate, "resource_id"), version_id=version_id, score=dense_score,
        sparse_score=sparse_score, fused_rank_score=fused_rank_score, score_basis="rrf-v1",
        collection_policy_version="hybrid-v1", collection_name=hit.collection_name,
        chunk_index=chunk_index, page=page, text=text,
    )
