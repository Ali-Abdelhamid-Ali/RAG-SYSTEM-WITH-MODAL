"""Moderator-only routes for shared course material over the isolated library.

Every route resolves a signed library-administrator actor through
``scr.integrations.library_api.resolve_library_actor``.  When no library
runtime is mounted that answers 503 ``library_not_configured`` in the canonical
``{error, detail, request_id}`` envelope.  The legacy parent resource-catalog
branches were retired on 2026-10-06.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, File, Form, Query, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from scr.controllers.basecontroller import BadRequest
from scr.integrations.library_api import LibraryApiService, library_error_http, resolve_library_actor
from scr.routes.schemes.common import JobAcceptedResponse, LibraryDeletionResponse
from scr.routes.schemes.project import AcademicResourceResponse, PublicationRequest
from scr.routes.schemes.library import (
    LibraryChapterCreateRequest,
    LibraryDisplayTitleRequest,
    LibraryNodeResponse,
    LibraryResourceListResponse,
    LibraryResourceResponse,
    LibraryTreeResponse,
    LibraryVersionListResponse,
    LibraryVersionPreviewResponse,
    LibraryVersionResponse,
    LibraryWebStageRequest,
)
from scr.routes.uploads import read_upload_limited
from scr.shared.service_auth import ServicePurpose

router = APIRouter(prefix="/admin", tags=["admin-academic-resources"])


@router.post(
    "/academic-resources",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobAcceptedResponse,
)
async def submit_academic_resource(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    course_ref: Annotated[str | None, Form(max_length=255)] = None,
    chapter_ref: Annotated[str | None, Form(max_length=255)] = None,
    # Required in an LMS course: the lesson (``lms:lesson:...``) the file belongs to.
    lesson_ref: Annotated[str | None, Form(max_length=255)] = None,
    title: Annotated[str | None, Form(max_length=512)] = None,
    idempotency_key: Annotated[str | None, Form(max_length=128)] = None,
    resource_id: Annotated[str | None, Form(max_length=64)] = None,
) -> JobAcceptedResponse:
    try:
        resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
        if not isinstance(course_ref, str) or not course_ref:
            raise BadRequest("library course_ref is required")
        if not isinstance(chapter_ref, str) or not chapter_ref:
            raise BadRequest("public library resources require a chapter_ref")
        if not isinstance(idempotency_key, str):
            raise BadRequest("library idempotency_key is required")
        content = await read_upload_limited(file)
        try:
            accepted = await run_in_threadpool(
                LibraryApiService(resolved.runtime).stage_file,
                actor=resolved.actor,
                scope="public",
                course_ref=course_ref,
                chapter_ref=chapter_ref,
                lesson_ref=lesson_ref or None,
                title=title,
                filename=file.filename or "resource",
                content_type=file.content_type,
                content=content,
                idempotency_key=idempotency_key,
                resource_id=_library_uuid(resource_id) if resource_id is not None else None,
            )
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


@router.post("/academic-resources/web", status_code=status.HTTP_202_ACCEPTED, response_model=JobAcceptedResponse)
async def submit_academic_web_resource(
    request: Request, payload: LibraryWebStageRequest
) -> JobAcceptedResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        accepted = await run_in_threadpool(
            LibraryApiService(resolved.runtime).stage_web,
            actor=resolved.actor, scope="public", course_ref=payload.course_ref, chapter_ref=payload.chapter_ref,
            lesson_ref=payload.lesson_ref, title=payload.title, source_url=str(payload.url), idempotency_key=payload.idempotency_key,
            resource_id=payload.resource_id,
        )
    except Exception as error:
        raise library_error_http(error) from error
    return JobAcceptedResponse(
        job_id=str(accepted.job_id), resource_id=str(accepted.resource_id),
        version_id=str(accepted.version_id), status=accepted.status,
    )


@router.get("/academic-resources/tree", response_model=LibraryTreeResponse)
async def get_academic_tree(
    request: Request, course_ref: str | None = Query(default=None, min_length=1, max_length=255)
) -> LibraryTreeResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        management = LibraryApiService(resolved.runtime).management
        nodes = await run_in_threadpool(
            management.list_tree if course_ref is not None else management.list_tree_for_actor,
            actor=resolved.actor,
            **({"course_ref": course_ref} if course_ref is not None else {}),
        )
    except Exception as error:
        raise library_error_http(error) from error
    return LibraryTreeResponse(items=[_node_response(node) for node in nodes])


@router.post("/academic-resources/chapters", response_model=LibraryNodeResponse, status_code=status.HTTP_201_CREATED)
async def create_academic_chapter(
    request: Request, payload: LibraryChapterCreateRequest
) -> LibraryNodeResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        node = await run_in_threadpool(
            LibraryApiService(resolved.runtime).management.create_chapter,
            actor=resolved.actor,
            course_ref=payload.course_ref,
            parent_alias=payload.parent_alias,
            title=payload.title,
        )
    except Exception as error:
        raise library_error_http(error) from error
    return _node_response(node)


@router.patch("/academic-resources/nodes/{node_id}", response_model=LibraryNodeResponse)
async def rename_academic_node(
    request: Request, node_id: str, payload: LibraryDisplayTitleRequest
) -> LibraryNodeResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        node = await run_in_threadpool(
            LibraryApiService(resolved.runtime).management.rename_node_display,
            actor=resolved.actor,
            node_id=_library_uuid(node_id),
            title=payload.title,
        )
    except Exception as error:
        raise library_error_http(error) from error
    return _node_response(node)


@router.delete("/academic-resources/nodes/{node_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_empty_academic_node(request: Request, node_id: str) -> Response:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        await run_in_threadpool(
            LibraryApiService(resolved.runtime).management.delete_empty_local_chapter,
            actor=resolved.actor,
            node_id=_library_uuid(node_id),
        )
    except Exception as error:
        raise library_error_http(error) from error
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/academic-resources", response_model=LibraryResourceListResponse)
async def list_academic_resources(
    request: Request, course_ref: str = Query(min_length=1, max_length=255)
) -> LibraryResourceListResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        resources = await run_in_threadpool(
            LibraryApiService(resolved.runtime).management.list_resources,
            actor=resolved.actor,
            course_ref=course_ref,
            scope="public",
        )
    except Exception as error:
        raise library_error_http(error) from error
    return LibraryResourceListResponse(items=[_resource_response(resource) for resource in resources])


@router.get("/academic-resources/{resource_id}/versions", response_model=LibraryVersionListResponse)
async def list_academic_versions(request: Request, resource_id: str) -> LibraryVersionListResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        versions = await run_in_threadpool(
            LibraryApiService(resolved.runtime).management.list_versions,
            actor=resolved.actor,
            resource_id=_library_uuid(resource_id),
        )
    except Exception as error:
        raise library_error_http(error) from error
    return LibraryVersionListResponse(items=[_version_response(version) for version in versions])


@router.get(
    "/academic-resources/{resource_id}/versions/{version_id}/preview",
    response_model=LibraryVersionPreviewResponse,
    response_model_exclude_none=True,
)
async def preview_academic_version(
    request: Request, resource_id: str, version_id: str, limit: int = Query(default=4_000, ge=1, le=16_000)
) -> LibraryVersionPreviewResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        preview = await run_in_threadpool(
            LibraryApiService(resolved.runtime).management.version_preview,
            actor=resolved.actor,
            resource_id=_library_uuid(resource_id),
            version_id=_library_uuid(version_id),
            limit=limit,
        )
    except Exception as error:
        raise library_error_http(error) from error
    return LibraryVersionPreviewResponse(
        resource_id=preview.resource_id,
        version_id=preview.version_id,
        version_number=preview.version_number,
        state=preview.state,
        indexed=preview.indexed,
        preview_text=preview.preview_text,
        chunks=[
            {
                "index": chunk.index,
                "text": chunk.text,
                "page": chunk.page,
                "pages": list(chunk.pages),
                "source_spans": [
                    {"page": span.page, "start": span.start, "end": span.end}
                    for span in chunk.source_spans
                ],
                "token_count": chunk.token_count,
                "boundary_reason": chunk.boundary_reason,
            }
            for chunk in getattr(preview, "chunks", ())
        ],
        truncated=getattr(preview, "truncated", False),
        chunking=getattr(preview, "chunking", None),
        chunking_fingerprint=getattr(preview, "chunking_fingerprint", None),
    )


@router.patch(
    "/academic-resources/{resource_id}/publication",
    response_model=AcademicResourceResponse,
)
async def set_resource_publication(
    request: Request, resource_id: str, payload: PublicationRequest
) -> AcademicResourceResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        service = LibraryApiService(resolved.runtime)
        library_resource_id = _library_uuid(resource_id)
        if payload.published:
            if payload.version_id is None:
                raise BadRequest("library version_id is required for publication")
            await run_in_threadpool(
                service.approve_public_version,
                actor=resolved.actor,
                resource_id=library_resource_id,
                version_id=payload.version_id,
            )
            resource = await run_in_threadpool(
                service.management.get_resource_metadata,
                actor=resolved.actor,
                resource_id=library_resource_id,
            )
        else:
            resource = await run_in_threadpool(
                service.management.unpublish_public_resource,
                actor=resolved.actor,
                resource_id=library_resource_id,
            )
    except Exception as error:
        raise library_error_http(error) from error
    return AcademicResourceResponse(
        resource_id=str(resource.id),
        resource_type="library",
        title=resource.title,
        course_offering_id=resource.course_ref,
        published=resource.publication_state == "published",
        status=resource.publication_state,
        created_at=resource.created_at.isoformat(),
    )


@router.delete(
    "/academic-resources/{resource_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={status.HTTP_202_ACCEPTED: {"model": LibraryDeletionResponse}},
)
async def delete_resource(request: Request, resource_id: str) -> Response:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        accepted = await run_in_threadpool(
            LibraryApiService(resolved.runtime).request_resource_deletion,
            actor=resolved.actor,
            resource_id=_library_uuid(resource_id),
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
    "/academic-resources/{resource_id}/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobAcceptedResponse,
)
async def reindex_resource(request: Request, resource_id: str) -> JobAcceptedResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY_ADMIN)
    try:
        library_resource_id = _library_uuid(resource_id)
        accepted = await run_in_threadpool(
            LibraryApiService(resolved.runtime).retry_active_resource,
            actor=resolved.actor,
            resource_id=library_resource_id,
        )
    except Exception as error:
        raise library_error_http(error) from error
    return JobAcceptedResponse(
        job_id=str(accepted.job_id),
        resource_id=str(accepted.resource_id),
        version_id=str(accepted.version_id),
        status=accepted.status,
    )


def _node_response(node) -> LibraryNodeResponse:
    return LibraryNodeResponse(
        id=node.id,
        local_alias=node.local_alias,
        kind=node.kind,
        title=node.title,
        display_title=node.display_title,
        parent_id=node.parent_id,
        course_ref=node.course_ref,
    )


def _resource_response(resource) -> LibraryResourceResponse:
    return LibraryResourceResponse(
        id=resource.id,
        scope=resource.scope,
        course_ref=resource.course_ref,
        chapter_ref=resource.chapter_ref,
        title=resource.title,
        publication_state=resource.publication_state,
        active_version_id=resource.active_version_id,
        created_at=resource.created_at.isoformat(),
    )


def _version_response(version) -> LibraryVersionResponse:
    return LibraryVersionResponse(
        id=version.id,
        version_number=version.version_number,
        state=version.state,
        source_name=version.source_name,
        source_media_type=version.source_media_type,
        source_kind=version.source_kind,
        indexed=version.indexed_text_digest == version.text_digest and version.text_digest is not None,
        created_at=version.created_at.isoformat(),
    )


def _library_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except (TypeError, ValueError) as error:
        raise BadRequest("library resource id is invalid") from error
