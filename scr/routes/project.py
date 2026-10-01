"""Admin-only routes for shared course material and exam ingestion."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, Request, Response, UploadFile, status
from starlette.concurrency import run_in_threadpool

from scr.controllers.contracts import AcademicResourceCommand
from scr.routes.dependencies import get_project_controller
from scr.routes.schemes.common import JobAcceptedResponse
from scr.routes.schemes.project import AcademicResourceResponse, PublicationRequest
from scr.routes.uploads import read_upload_limited
from scr.stores.access.request_context import (
    get_job_queue,
    get_resource_catalog,
    get_student_access_context,
)

router = APIRouter(prefix="/admin", tags=["admin-academic-resources"])


@router.post(
    "/academic-resources",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobAcceptedResponse,
)
async def submit_academic_resource(
    request: Request,
    resource_type: Annotated[str, Form(min_length=1, max_length=32)],
    course_offering_id: Annotated[str, Form(min_length=1, max_length=128)],
    title: Annotated[str, Form(min_length=1, max_length=255)],
    published: Annotated[bool, Form()],
    file: Annotated[UploadFile, File(...)],
    exam_id: Annotated[str | None, Form(max_length=128)] = None,
) -> JobAcceptedResponse:
    try:
        content = await read_upload_limited(file)
        result = await run_in_threadpool(
            get_project_controller(request).submit_resource,
            access=get_student_access_context(request),
            resource_catalog=get_resource_catalog(request),
            job_queue=get_job_queue(request),
            command=AcademicResourceCommand(
                resource_type=resource_type,
                course_offering_id=course_offering_id,
                title=title,
                published=published,
                filename=file.filename or "resource",
                content=content,
                content_type=file.content_type,
                exam_id=exam_id,
            ),
        )
    finally:
        await file.close()
    return JobAcceptedResponse(
        job_id=result.job_id, resource_id=result.subject_id, status=result.status
    )


@router.patch(
    "/academic-resources/{resource_id}/publication",
    response_model=AcademicResourceResponse,
)
async def set_resource_publication(
    request: Request, resource_id: str, payload: PublicationRequest
) -> AcademicResourceResponse:
    result = await run_in_threadpool(
        get_project_controller(request).set_publication,
        access=get_student_access_context(request),
        resource_catalog=get_resource_catalog(request),
        resource_id=resource_id,
        published=payload.published,
    )
    return AcademicResourceResponse.model_validate(result, from_attributes=True)


@router.delete("/academic-resources/{resource_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_resource(request: Request, resource_id: str) -> Response:
    await run_in_threadpool(
        get_project_controller(request).delete_resource,
        access=get_student_access_context(request),
        resource_catalog=get_resource_catalog(request),
        resource_id=resource_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/academic-resources/{resource_id}/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobAcceptedResponse,
)
async def reindex_resource(request: Request, resource_id: str) -> JobAcceptedResponse:
    result = await run_in_threadpool(
        get_project_controller(request).reindex_resource,
        access=get_student_access_context(request),
        resource_catalog=get_resource_catalog(request),
        job_queue=get_job_queue(request),
        resource_id=resource_id,
    )
    return JobAcceptedResponse(
        job_id=result.job_id, resource_id=result.subject_id, status=result.status
    )
