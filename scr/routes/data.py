"""Private student-file routes over the isolated library runtime.

Every route resolves a signed library actor through
``scr.integrations.library_api.resolve_library_actor``.  When no library
runtime is mounted that answers 503 ``library_not_configured`` in the canonical
``{error, detail, request_id}`` envelope -- after the service signature is
verified and before a request body byte is read.  The legacy parent
catalog/queue branches that used to answer here were retired on 2026-10-06.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID
import base64
import json
from datetime import UTC, datetime

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse, Response as ContentResponse
from starlette.concurrency import run_in_threadpool

from scr.controllers.basecontroller import BadRequest
from scr.integrations.library_api import LibraryApiService, library_error_http, resolve_library_actor
from scr.routes.schemes.common import JobAcceptedResponse, LibraryDeletionResponse
from scr.routes.schemes.data import PrivateFileListResponse, WebIngestRequest
from scr.routes.schemes.library import LibraryNodeResponse, LibraryTreeResponse
from scr.routes.uploads import read_upload_limited
from scr.shared.service_auth import ServicePurpose

router = APIRouter(prefix="/data", tags=["data"])


@router.post("/documents", status_code=status.HTTP_202_ACCEPTED, response_model=JobAcceptedResponse)
async def submit_document(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    course_ref: Annotated[str | None, Form(max_length=255)] = None,
    chapter_ref: Annotated[str | None, Form(max_length=255)] = None,
    title: Annotated[str | None, Form(max_length=512)] = None,
    idempotency_key: Annotated[str | None, Form(max_length=128)] = None,
) -> JobAcceptedResponse:
    """Durably stage a private source; the library worker extracts and indexes it."""
    try:
        resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
        if not isinstance(course_ref, str) or not course_ref:
            raise BadRequest("library course_ref is required")
        if not isinstance(idempotency_key, str):
            raise BadRequest("library idempotency_key is required")
        content = await read_upload_limited(file)
        try:
            accepted = await run_in_threadpool(
                LibraryApiService(resolved.runtime).stage_file,
                actor=resolved.actor,
                scope="private",
                course_ref=course_ref,
                chapter_ref=chapter_ref,
                title=title,
                filename=file.filename or "upload",
                content_type=file.content_type,
                content=content,
                idempotency_key=idempotency_key,
            )
        except HTTPException:
            raise
        except Exception as error:
            raise library_error_http(error) from error
        return JobAcceptedResponse(
            job_id=str(accepted.job_id),
            resource_id=str(accepted.resource_id),
            version_id=str(accepted.version_id),
            status=accepted.status,
        )
    finally:
        await file.close()


@router.post("/web", status_code=status.HTTP_202_ACCEPTED, response_model=JobAcceptedResponse)
async def submit_web(request: Request, payload: WebIngestRequest) -> JobAcceptedResponse:
    # ``stage_web`` refuses a non-public URL (``safe_web.validate_public_url``)
    # before anything is staged; the worker re-checks it at fetch time.
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
    if not isinstance(payload.course_ref, str) or not isinstance(payload.idempotency_key, str):
        raise BadRequest("library course_ref and idempotency_key are required")
    try:
        accepted = await run_in_threadpool(
            LibraryApiService(resolved.runtime).stage_web,
            actor=resolved.actor, scope="private", course_ref=payload.course_ref,
            chapter_ref=payload.chapter_ref, title=payload.title or str(payload.url),
            source_url=str(payload.url), idempotency_key=payload.idempotency_key,
        )
    except Exception as error:
        raise library_error_http(error) from error
    return JobAcceptedResponse(
        job_id=str(accepted.job_id), resource_id=str(accepted.resource_id),
        version_id=str(accepted.version_id), status=accepted.status,
    )


@router.get("/library/tree", response_model=LibraryTreeResponse)
async def get_library_tree(
    request: Request, course_ref: str | None = Query(default=None, min_length=1, max_length=255)
) -> LibraryTreeResponse:
    """Read an actor-scoped academic tree; no source bytes or vectors leave storage."""

    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
    try:
        management = LibraryApiService(resolved.runtime).management
        nodes = await run_in_threadpool(
            management.list_tree if course_ref is not None else management.list_tree_for_actor,
            actor=resolved.actor,
            **({"course_ref": course_ref} if course_ref is not None else {}),
        )
    except Exception as error:
        raise library_error_http(error) from error
    return LibraryTreeResponse(items=[
        LibraryNodeResponse(
            id=node.id,
            local_alias=node.local_alias,
            kind=node.kind,
            title=node.title,
            display_title=node.display_title,
            parent_id=node.parent_id,
            course_ref=node.course_ref,
        )
        for node in nodes
    ])


@router.get("/my-files", response_model=PrivateFileListResponse)
async def list_my_files(
    request: Request,
    cursor: str | None = Query(default=None, max_length=512),
    limit: int = Query(default=50, ge=1, le=100),
    course_ref: str | None = Query(default=None, max_length=255),
) -> PrivateFileListResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
    if not isinstance(course_ref, str) or not course_ref:
        raise BadRequest("library course_ref is required")
    try:
        page = await run_in_threadpool(
            LibraryApiService(resolved.runtime).list_private_resources_page,
            actor=resolved.actor,
            course_ref=course_ref,
            cursor=_decode_library_cursor(cursor) if cursor else None,
            limit=limit,
        )
    except HTTPException:
        raise
    except Exception as error:
        raise library_error_http(error) from error
    return PrivateFileListResponse(
        items=[
            {
                "file_id": str(item.resource_id),
                "filename": item.source_name or item.title,
                "token_count": item.token_count,
                "storage_mode": "library",
                "created_at": _as_utc(item.created_at).isoformat(),
                "status": item.state,
                "source_size_bytes": item.original_size_bytes,
                "content_type": item.source_media_type,
                "origin_chat_id": None,
            }
            for item in page.items
        ],
        next_cursor=_encode_library_cursor(page.next_cursor) if page.next_cursor else None,
        total=None,
    )


@router.get("/my-files/{file_id}/download")
async def download_my_file(request: Request, file_id: str) -> ContentResponse:
    if getattr(request.app.state, "rag_library_runtime", None) is None:
        raise HTTPException(status_code=404, detail="not_found")
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
    try:
        download, content = await run_in_threadpool(
            LibraryApiService(resolved.runtime).private_download,
            actor=resolved.actor, resource_id=_library_uuid(file_id),
        )
    except Exception as error:
        raise library_error_http(error) from error
    # The repository never exposes the storage path. Only the bounded,
    # owner-authorized bytes and a sanitized source filename leave this route.
    filename = download.source_name.replace('"', "_").replace("\r", "_").replace("\n", "_")
    return ContentResponse(
        content=content, media_type=download.source_media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete(
    "/my-files/{file_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={status.HTTP_202_ACCEPTED: {"model": LibraryDeletionResponse}},
)
async def delete_my_file(request: Request, file_id: str) -> Response:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
    try:
        accepted = await run_in_threadpool(
            LibraryApiService(resolved.runtime).request_resource_deletion,
            actor=resolved.actor,
            resource_id=_library_uuid(file_id),
        )
    except Exception as error:
        raise library_error_http(error) from error
    response = LibraryDeletionResponse(
        jobs=[
            JobAcceptedResponse(
                job_id=str(job.job_id),
                resource_id=str(job.resource_id),
                version_id=str(job.version_id),
                status=job.status,
            )
            for job in accepted
        ]
    )
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=response.model_dump())


@router.post(
    "/my-files/{file_id}/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobAcceptedResponse,
)
async def reindex_my_file(request: Request, file_id: str) -> JobAcceptedResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
    try:
        resource_id = _library_uuid(file_id)
        accepted = await run_in_threadpool(
            LibraryApiService(resolved.runtime).retry_active_resource,
            actor=resolved.actor,
            resource_id=resource_id,
        )
    except Exception as error:
        raise library_error_http(error) from error
    return JobAcceptedResponse(
        job_id=str(accepted.job_id),
        resource_id=str(accepted.resource_id),
        version_id=str(accepted.version_id),
        status=accepted.status,
    )


def _library_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except (TypeError, ValueError) as error:
        raise BadRequest("library resource id is invalid") from error


def _encode_library_cursor(cursor: tuple[datetime, UUID]) -> str:
    created_at, resource_id = cursor
    payload = json.dumps(
        {"created_at": _as_utc(created_at).isoformat(), "resource_id": str(resource_id)},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_library_cursor(value: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        data = json.loads(raw.decode("utf-8"))
        if set(data) != {"created_at", "resource_id"}:
            raise ValueError
        created_at = datetime.fromisoformat(data["created_at"])
        resource_id = UUID(data["resource_id"])
        if created_at.tzinfo is None:
            raise ValueError
        return (_as_utc(created_at), resource_id)
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BadRequest("library cursor is invalid") from error


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
